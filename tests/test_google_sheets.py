from __future__ import annotations

import json
import logging
import sys
from types import ModuleType, SimpleNamespace
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from integrations.google_sheets import (
    ORDER_HEADERS,
    GoogleSheetsAPIError,
    GoogleSheetsClient,
    GoogleSheetsConfig,
    GoogleSheetsConfigurationError,
    load_google_sheets_config,
    order_to_row,
)


class _Request:
    def __init__(self, response=None, error: Exception | None = None):
        self.response = response or {}
        self.error = error

    def execute(self):
        if self.error:
            raise self.error
        return self.response


class _Values:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.get_calls = []
        self.update_calls = []
        self.append_calls = []

    def get(self, **kwargs):
        self.get_calls.append(kwargs)
        return _Request({"values": self.rows})

    def update(self, **kwargs):
        self.update_calls.append(kwargs)
        return _Request({"updatedRows": 1, "updatedCells": 12})

    def append(self, **kwargs):
        self.append_calls.append(kwargs)
        return _Request(
            {
                "updates": {
                    "updatedRows": 1,
                    "updatedCells": 12,
                    "updatedRange": "Orders!A2:L2",
                }
            }
        )


class _Spreadsheets:
    def __init__(self, values=None, metadata=None, metadata_error=None):
        self._values = values or _Values()
        self._metadata = metadata or {
            "spreadsheetId": "sheet-id",
            "properties": {"title": "Orders Test"},
        }
        self._metadata_error = metadata_error

    def values(self):
        return self._values

    def get(self, **_kwargs):
        return _Request(self._metadata, self._metadata_error)


class _Service:
    def __init__(self, spreadsheets):
        self._spreadsheets = spreadsheets

    def spreadsheets(self):
        return self._spreadsheets


def _client(tmp_path: Path, values: _Values | None = None) -> GoogleSheetsClient:
    service_file = tmp_path / "service-account.json"
    service_file.write_text("test-only, not credentials", encoding="utf-8")
    config = GoogleSheetsConfig(
        enabled=True,
        spreadsheet_id="sheet-id",
        service_account_file=service_file,
    )
    return GoogleSheetsClient(
        config,
        _Service(_Spreadsheets(values=values)),
    )


def _order():
    return type(
        "OrderRecord",
        (),
        {
            "order_number": "ORD-100",
            "product": type("ProductRecord", (), {"name": "Cake"})(),
            "quantity": Decimal("2.000"),
            "unit": "kg",
            "order_status": "confirmed",
            "delivery_date": date(2026, 8, 1),
            "delivery_time": time(10, 30),
            "total_amount": Decimal("120.00"),
            "paid_amount": Decimal("20.00"),
            "balance_amount": Decimal("100.00"),
            "payment_status": "partially_paid",
            "updated_at": datetime(2026, 7, 1, tzinfo=timezone.utc),
            "delivery_address": "Private address",
            "notes": "Private notes",
            "customer": type(
                "CustomerRecord",
                (),
                {"name": "Private customer", "phone": "private phone"},
            )(),
        },
    )()


def test_missing_sheets_credentials_are_reported_without_real_secrets() -> None:
    with pytest.raises(GoogleSheetsConfigurationError) as error:
        GoogleSheetsClient.from_environment(
            {
                "GOOGLE_SHEETS_ENABLED": "true",
                "GOOGLE_SHEETS_SPREADSHEET_ID": "sheet-id",
            }
        )

    assert error.value.category == "missing_service_account_file"
    assert "private" not in str(error.value).lower()


def test_missing_spreadsheet_id_is_rejected_before_client_creation() -> None:
    config = load_google_sheets_config(
        {
            "GOOGLE_SHEETS_ENABLED": "true",
            "GOOGLE_SERVICE_ACCOUNT_FILE": "service-account.json",
        }
    )

    assert config.configuration_error is not None
    assert config.configuration_error.category == "missing_spreadsheet_id"
    with pytest.raises(GoogleSheetsConfigurationError) as error:
        GoogleSheetsClient(config, _Service(_Spreadsheets()))
    assert error.value.category == "missing_spreadsheet_id"


def test_invalid_enabled_configuration_is_rejected() -> None:
    with pytest.raises(GoogleSheetsConfigurationError) as error:
        load_google_sheets_config({"GOOGLE_SHEETS_ENABLED": "sometimes"})
    assert error.value.category == "invalid_enabled_value"


def test_invalid_service_account_file_is_rejected_without_echoing_file_contents(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    credentials_file = tmp_path / "invalid-service-account.json"
    credentials_file.write_text(
        '{"private_key": "do-not-log-this"}',
        encoding="utf-8",
    )

    with pytest.raises(GoogleSheetsConfigurationError) as error:
        GoogleSheetsClient.from_environment(
            {
                "GOOGLE_SHEETS_ENABLED": "true",
                "GOOGLE_SHEETS_SPREADSHEET_ID": "sheet-id",
                "GOOGLE_SERVICE_ACCOUNT_FILE": str(credentials_file),
            }
        )

    assert error.value.category == "invalid_credentials"
    assert "do-not-log-this" not in str(error.value)
    assert "do-not-log-this" not in caplog.text
    assert str(credentials_file) not in caplog.text


def test_unconfigured_by_default_without_credentials() -> None:
    config = load_google_sheets_config({})
    assert not config.enabled
    assert not config.configured
    assert config.configuration_error is not None
    assert config.configuration_error.category == "disabled"


def test_actual_connection_requires_successful_metadata_response(tmp_path: Path) -> None:
    client = _client(tmp_path)
    assert client.test_connection().title == "Orders Test"

    service_file = tmp_path / "service-account.json"
    config = GoogleSheetsConfig(True, "sheet-id", service_file)
    failing = GoogleSheetsClient(
        config,
        _Service(
            _Spreadsheets(
                metadata_error=TimeoutError("do not expose request details")
            )
        ),
    )
    with pytest.raises(GoogleSheetsAPIError) as error:
        failing.test_connection()
    assert error.value.category == "network_error"
    assert "request details" not in str(error.value)


def test_read_existing_order_rows_requests_all_twelve_columns(
    tmp_path: Path,
) -> None:
    values = _Values([list(ORDER_HEADERS)])
    client = _client(tmp_path, values)

    assert client.read_existing_order_rows() == [list(ORDER_HEADERS)]
    assert values.get_calls[0]["range"] == "Orders!A:L"


def test_http_api_error_logs_safe_status_message_and_reason(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class MockHttpError(Exception):
        def __init__(self) -> None:
            self.resp = SimpleNamespace(status=403)
            self.content = json.dumps(
                {
                    "error": {
                        "message": "Permission denied; access_token=do-not-log",
                        "errors": [{"reason": "forbidden"}],
                    }
                }
            ).encode()

    class MockGoogleAuthError(Exception):
        pass

    class MockHttpLib2Error(Exception):
        pass

    google_module = ModuleType("google")
    google_module.__path__ = []
    auth_module = ModuleType("google.auth")
    auth_module.__path__ = []
    auth_exceptions = ModuleType("google.auth.exceptions")
    auth_exceptions.GoogleAuthError = MockGoogleAuthError
    google_module.auth = auth_module
    auth_module.exceptions = auth_exceptions

    googleapiclient_module = ModuleType("googleapiclient")
    googleapiclient_module.__path__ = []
    googleapiclient_errors = ModuleType("googleapiclient.errors")
    googleapiclient_errors.HttpError = MockHttpError
    googleapiclient_module.errors = googleapiclient_errors

    httplib2_module = ModuleType("httplib2")
    httplib2_module.HttpLib2Error = MockHttpLib2Error
    for name, module in (
        ("google", google_module),
        ("google.auth", auth_module),
        ("google.auth.exceptions", auth_exceptions),
        ("googleapiclient", googleapiclient_module),
        ("googleapiclient.errors", googleapiclient_errors),
        ("httplib2", httplib2_module),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    class FailedRequest:
        def execute(self):
            raise MockHttpError()

    with caplog.at_level(logging.WARNING, logger="integrations.google_sheets"):
        with pytest.raises(GoogleSheetsAPIError):
            GoogleSheetsClient._execute(FailedRequest())

    assert "status=403" in caplog.text
    assert "Permission denied" in caplog.text
    assert "reason=forbidden" in caplog.text
    assert "do-not-log" not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_existing_order_row_is_updated_instead_of_appended(tmp_path: Path) -> None:
    values = _Values([list(ORDER_HEADERS), ["ORD-100"] + ["old"] * 11])
    client = _client(tmp_path, values)

    receipt = client.upsert_order(_order())

    assert receipt.operation == "updated"
    assert receipt.row_number == 2
    assert len(values.update_calls) == 1
    assert values.update_calls[0]["range"] == "Orders!A2:L2"
    assert not values.append_calls


def test_existing_duplicate_rows_are_not_silently_reported_as_synced(
    tmp_path: Path,
) -> None:
    values = _Values(
        [
            list(ORDER_HEADERS),
            ["ORD-100"] + ["old"] * 11,
            ["ORD-100"] + ["older"] * 11,
        ]
    )
    client = _client(tmp_path, values)

    with pytest.raises(GoogleSheetsAPIError) as error:
        client.upsert_order(_order())

    assert error.value.category == "duplicate_remote_rows"
    assert not values.update_calls
    assert not values.append_calls


def test_new_order_is_appended_only_after_write_confirmation(tmp_path: Path) -> None:
    values = _Values([list(ORDER_HEADERS)])
    client = _client(tmp_path, values)

    receipt = client.upsert_order(_order())

    assert receipt.operation == "appended"
    assert receipt.row_number == 2
    assert len(values.append_calls) == 1
    assert values.append_calls[0]["body"]["values"][0][0] == "ORD-100"


def test_empty_tab_initializes_headers_then_appends(tmp_path: Path) -> None:
    values = _Values()
    client = _client(tmp_path, values)

    receipt = client.upsert_order(_order())

    assert receipt.operation == "appended"
    assert values.update_calls[0]["body"]["values"] == [list(ORDER_HEADERS)]
    assert len(values.append_calls) == 1


def test_order_columns_preserve_typed_values_and_special_characters_as_raw_text(
    tmp_path: Path,
) -> None:
    special_product_name = '=1+HYPERLINK("https://example.invalid")\nCafé, bread'
    order = _order()
    order.product.name = special_product_name
    values = _Values([list(ORDER_HEADERS)])
    client = _client(tmp_path, values)

    row = order_to_row(order)
    receipt = client.upsert_order(order)

    assert tuple(ORDER_HEADERS) == (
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
    assert len(row) == len(ORDER_HEADERS) == 12
    assert row[1] == special_product_name
    assert row[2:4] == ["2.000", "kg"]
    assert row[5:7] == ["2026-08-01", "10:30:00"]
    assert row[7:10] == ["120.00", "20.00", "100.00"]
    assert receipt.operation == "appended"
    append = values.append_calls[0]
    assert append["valueInputOption"] == "RAW"
    assert append["body"]["values"] == [row]


def test_order_row_excludes_customer_and_other_private_details() -> None:
    serialized = "\n".join(order_to_row(_order()))

    assert "Private customer" not in serialized
    assert "private phone" not in serialized
    assert "Private address" not in serialized
    assert "Private notes" not in serialized
    assert "ORD-100" in serialized
