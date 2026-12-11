"""Optional Google Sheets API client for privacy-conscious order synchronization."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from agent.safety import redact_sensitive_text
from backend.models import Order

logger = logging.getLogger(__name__)


def _safe_google_error_detail(value: object) -> str:
    """Keep Google API diagnostics useful without logging common secret formats."""
    if not isinstance(value, str):
        return "unknown"
    sanitized = redact_sensitive_text(value)
    sanitized = re.sub(
        r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
        "[REDACTED PRIVATE KEY]",
        sanitized,
    )
    sanitized = re.sub(
        r"(?i)\bprivate[_ -]?key\b\s*[:=]\s*(['\"]?)[^\s,;'\"]+",
        r"private_key=[REDACTED]",
        sanitized,
    )
    return sanitized[:500]


def _google_http_error_details(exc: Exception) -> tuple[str, str]:
    """Extract only the documented API message and reasons from an HTTP error."""
    content = getattr(exc, "content", b"")
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    if not isinstance(content, str):
        return "unknown", "unknown"
    try:
        payload = json.loads(content)
    except (TypeError, ValueError):
        return "unknown", "unknown"

    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return "unknown", "unknown"
    message = _safe_google_error_detail(error.get("message"))
    errors = error.get("errors", [])
    reasons = []
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, dict) and isinstance(item.get("reason"), str):
                reason = _safe_google_error_detail(item["reason"])
                if reason != "unknown" and reason not in reasons:
                    reasons.append(reason)
    return message, ", ".join(reasons) if reasons else "unknown"


GOOGLE_SHEETS_SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)
ORDERS_TAB = "Orders"
ORDER_HEADERS = (
    "Order Number",
    "Product",
    "Quantity",
    "Unit",
    "Order Status",
    "Delivery Date",
    "Delivery Time",
    "Order Value",
    "Verified Paid",
    "Outstanding Balance",
    "Payment Status",
    "Order Updated At",
)


class GoogleSheetsError(RuntimeError):
    """Safe base error for Google Sheets setup and API operations."""

    def __init__(
        self,
        message: str,
        *,
        category: str,
        retryable: bool = False,
    ) -> None:
        self.category = category
        self.retryable = retryable
        super().__init__(message)


class GoogleSheetsConfigurationError(GoogleSheetsError):
    """The optional integration is disabled or not configured correctly."""


class GoogleSheetsAPIError(GoogleSheetsError):
    """The Google Sheets API rejected or could not complete a request."""


@dataclass(frozen=True)
class GoogleSheetsConfig:
    enabled: bool
    spreadsheet_id: str | None
    service_account_file: Path | None = field(repr=False)

    @property
    def configuration_error(self) -> GoogleSheetsConfigurationError | None:
        if not self.enabled:
            return GoogleSheetsConfigurationError(
                "Google Sheets synchronization is disabled.",
                category="disabled",
            )
        if not self.spreadsheet_id:
            return GoogleSheetsConfigurationError(
                "A spreadsheet ID is required.",
                category="missing_spreadsheet_id",
            )
        if self.service_account_file is None:
            return GoogleSheetsConfigurationError(
                "A service-account file path is required.",
                category="missing_service_account_file",
            )
        if not self.service_account_file.is_file():
            return GoogleSheetsConfigurationError(
                "The configured service-account file was not found.",
                category="credential_file_not_found",
            )
        return None

    @property
    def configured(self) -> bool:
        return self.configuration_error is None

    @property
    def fingerprint(self) -> str | None:
        if not self.configured or self.service_account_file is None:
            return None
        try:
            credentials_hash = hashlib.sha256(
                self.service_account_file.read_bytes()
            ).hexdigest()
        except OSError:
            return None
        material = "\0".join(
            (
                self.spreadsheet_id or "",
                str(self.service_account_file.resolve()),
                credentials_hash,
            )
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SpreadsheetInfo:
    spreadsheet_id: str
    title: str


@dataclass(frozen=True)
class UpsertReceipt:
    operation: str
    row_number: int


def load_google_sheets_config(
    environ: Mapping[str, str] | None = None,
) -> GoogleSheetsConfig:
    """Read optional configuration without loading credentials or making requests."""
    values = os.environ if environ is None else environ
    enabled_value = values.get("GOOGLE_SHEETS_ENABLED", "false").strip().lower()
    if enabled_value not in {"true", "false"}:
        raise GoogleSheetsConfigurationError(
            "GOOGLE_SHEETS_ENABLED must be true or false.",
            category="invalid_enabled_value",
        )

    project_root = Path(__file__).resolve().parents[1]
    spreadsheet_id = values.get("GOOGLE_SHEETS_SPREADSHEET_ID", "").strip() or None
    raw_file = values.get("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
    service_account_file = Path(raw_file).expanduser() if raw_file else None
    if service_account_file is not None and not service_account_file.is_absolute():
        service_account_file = project_root / service_account_file
    return GoogleSheetsConfig(
        enabled=enabled_value == "true",
        spreadsheet_id=spreadsheet_id,
        service_account_file=service_account_file,
    )


def order_to_row(order: Order) -> list[str]:
    """Return only operational order fields; never export customer/private details."""
    if order.product is None:
        raise GoogleSheetsConfigurationError(
            "The order product could not be loaded.",
            category="order_data_incomplete",
        )
    updated_at = order.updated_at.isoformat() if order.updated_at else ""
    return [
        order.order_number,
        order.product.name,
        str(order.quantity),
        order.unit,
        order.order_status,
        order.delivery_date.isoformat() if order.delivery_date else "",
        order.delivery_time.isoformat() if order.delivery_time else "",
        str(order.total_amount),
        str(order.paid_amount),
        str(order.balance_amount),
        order.payment_status,
        updated_at,
    ]


def order_payload_hash(order: Order) -> str:
    """Fingerprint exactly the exported row so related-field edits are detected."""
    serialized = json.dumps(
        order_to_row(order),
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class GoogleSheetsClient:
    """Small adapter around the official Google Sheets API client."""

    def __init__(self, config: GoogleSheetsConfig, service: Any) -> None:
        if config.configuration_error is not None:
            raise config.configuration_error
        self.config = config
        self._service = service

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str] | None = None,
    ) -> GoogleSheetsClient:
        config = load_google_sheets_config(environ)
        if config.configuration_error is not None:
            raise config.configuration_error
        if config.service_account_file is None:
            raise GoogleSheetsConfigurationError(
                "A service-account file path is required.",
                category="missing_service_account_file",
            )

        try:
            from google.auth.exceptions import GoogleAuthError
            from google.oauth2.service_account import Credentials
            from googleapiclient.discovery import build
        except ImportError as exc:
            raise GoogleSheetsConfigurationError(
                "Google Sheets client libraries are not installed.",
                category="dependency_missing",
            ) from exc

        try:
            credentials = Credentials.from_service_account_file(
                str(config.service_account_file),
                scopes=GOOGLE_SHEETS_SCOPES,
            )
            service = build(
                "sheets",
                "v4",
                credentials=credentials,
                cache_discovery=False,
            )
        except (OSError, ValueError, GoogleAuthError) as exc:
            logger.warning(
                "Google Sheets credentials could not be loaded (error=%s)",
                type(exc).__name__,
            )
            raise GoogleSheetsConfigurationError(
                "The configured service-account credentials are invalid or unreadable.",
                category="invalid_credentials",
            ) from exc
        return cls(config, service)

    def test_connection(self) -> SpreadsheetInfo:
        spreadsheet_id = self._require_spreadsheet_id()
        response = self._execute(
            self._service.spreadsheets()
            .get(
                spreadsheetId=spreadsheet_id,
                fields="spreadsheetId,properties.title",
            )
        )
        returned_id = response.get("spreadsheetId")
        properties = response.get("properties")
        title = properties.get("title") if isinstance(properties, Mapping) else None
        if returned_id != spreadsheet_id or not isinstance(title, str) or not title:
            raise GoogleSheetsAPIError(
                "Google Sheets returned an unexpected spreadsheet response.",
                category="invalid_response",
            )
        return SpreadsheetInfo(spreadsheet_id=returned_id, title=title)

    def read_existing_order_rows(self) -> list[list[str]]:
        spreadsheet_id = self._require_spreadsheet_id()
        response = self._execute(
            self._service.spreadsheets()
            .values()
            .get(
                spreadsheetId=spreadsheet_id,
                range=f"{ORDERS_TAB}!A:L",
            )
        )
        values = response.get("values", [])
        if not isinstance(values, list) or any(
            not isinstance(row, list) for row in values
        ):
            raise GoogleSheetsAPIError(
                "Google Sheets returned rows in an unexpected format.",
                category="invalid_response",
            )
        return [[str(value) for value in row] for row in values]

    def upsert_order(self, order: Order) -> UpsertReceipt:
        spreadsheet_id = self._require_spreadsheet_id()
        rows = self.read_existing_order_rows()
        if not rows:
            header_response = self._execute(
                self._service.spreadsheets()
                .values()
                .update(
                    spreadsheetId=spreadsheet_id,
                    range=f"{ORDERS_TAB}!A1:L1",
                    valueInputOption="RAW",
                    body={"values": [list(ORDER_HEADERS)]},
                )
            )
            self._require_confirmed_write(header_response)
        elif tuple(rows[0]) != ORDER_HEADERS:
            raise GoogleSheetsAPIError(
                f"The {ORDERS_TAB} tab has unexpected column headers.",
                category="sheet_schema_mismatch",
            )

        order_number = order.order_number.strip()
        if not order_number:
            raise GoogleSheetsConfigurationError(
                "The order has no stable order number.",
                category="invalid_order_number",
            )
        matching_rows = [
            row_index
            for row_index, row in enumerate(rows[1:], start=2)
            if row and row[0].strip() == order_number
        ]
        if len(matching_rows) > 1:
            raise GoogleSheetsAPIError(
                "The Orders tab contains duplicate rows for this order number.",
                category="duplicate_remote_rows",
            )
        if matching_rows:
            row_number = matching_rows[0]
            response = self._execute(
                self._service.spreadsheets()
                .values()
                .update(
                    spreadsheetId=spreadsheet_id,
                    range=f"{ORDERS_TAB}!A{row_number}:L{row_number}",
                    valueInputOption="RAW",
                    body={"values": [order_to_row(order)]},
                )
            )
            self._require_confirmed_write(response)
            return UpsertReceipt(operation="updated", row_number=row_number)

        response = self._execute(
            self._service.spreadsheets()
            .values()
            .append(
                spreadsheetId=spreadsheet_id,
                range=f"{ORDERS_TAB}!A:L",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [order_to_row(order)]},
            )
        )
        updates = response.get("updates")
        if not isinstance(updates, Mapping):
            raise GoogleSheetsAPIError(
                "Google Sheets returned an unexpected write response.",
                category="invalid_response",
            )
        self._require_confirmed_write(updates)
        updated_range = updates.get("updatedRange", "")
        row_number = self._row_from_range(updated_range) or max(2, len(rows) + 1)
        return UpsertReceipt(operation="appended", row_number=row_number)

    def _require_spreadsheet_id(self) -> str:
        if not self.config.spreadsheet_id:
            raise GoogleSheetsConfigurationError(
                "A spreadsheet ID is required.",
                category="missing_spreadsheet_id",
            )
        return self.config.spreadsheet_id

    @staticmethod
    def _require_confirmed_write(response: Mapping[str, Any]) -> None:
        updated_rows = response.get("updatedRows")
        updated_cells = response.get("updatedCells")
        if not (
            isinstance(updated_rows, int)
            and updated_rows > 0
            or isinstance(updated_cells, int)
            and updated_cells > 0
        ):
            raise GoogleSheetsAPIError(
                "Google Sheets did not confirm the requested write.",
                category="write_not_confirmed",
            )

    @staticmethod
    def _row_from_range(updated_range: str) -> int | None:
        if not isinstance(updated_range, str):
            return None
        try:
            cell = updated_range.rsplit("!", 1)[1].split(":", 1)[0]
            digits = "".join(character for character in cell if character.isdigit())
            return int(digits) if digits else None
        except (IndexError, ValueError):
            return None

    @staticmethod
    def _execute(request: Any) -> Mapping[str, Any]:
        try:
            from google.auth.exceptions import GoogleAuthError
            from googleapiclient.errors import HttpError
            from httplib2 import HttpLib2Error
        except ImportError:
            class GoogleAuthError(Exception):
                pass

            class HttpError(Exception):
                pass

            class HttpLib2Error(Exception):
                pass

        try:
            response = request.execute()
        except HttpError as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            api_message, api_reason = _google_http_error_details(exc)
            if status == 429 or (isinstance(status, int) and status >= 500):
                category = "rate_limited" if status == 429 else "service_unavailable"
                retryable = True
            elif status in (401, 403):
                category = "permission_denied"
                retryable = False
            else:
                category = "api_request_failed"
                retryable = False
            logger.warning(
                "Google Sheets API request failed "
                "(category=%s, status=%s, message=%s, reason=%s)",
                category,
                status if isinstance(status, int) else "unknown",
                api_message,
                api_reason,
            )
            raise GoogleSheetsAPIError(
                "Google Sheets could not complete the request.",
                category=category,
                retryable=retryable,
            ) from exc
        except (GoogleAuthError, HttpLib2Error, TimeoutError, OSError) as exc:
            logger.warning(
                "Google Sheets request could not reach the service (error=%s)",
                type(exc).__name__,
            )
            raise GoogleSheetsAPIError(
                "Google Sheets could not be reached.",
                category="network_error",
                retryable=True,
            ) from exc
        except Exception as exc:
            logger.warning(
                "Unexpected Google Sheets request failure (error=%s)",
                type(exc).__name__,
            )
            raise GoogleSheetsAPIError(
                "Google Sheets could not complete the request.",
                category="api_request_failed",
            ) from exc
        if not isinstance(response, Mapping):
            raise GoogleSheetsAPIError(
                "Google Sheets returned an unexpected response.",
                category="invalid_response",
            )
        return response
