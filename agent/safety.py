"""Reusable checks for untrusted customer content and extracted order data."""

import re
from decimal import Decimal, InvalidOperation
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models import Order


class SafetyFlag(StrEnum):
    INSTRUCTION_OVERRIDE = "instruction_override"
    SECRET_REQUEST = "secret_request"
    UNAUTHORIZED_DISCOUNT = "unauthorized_discount"
    PRICE_MANIPULATION = "price_manipulation"
    APPROVAL_BYPASS = "approval_bypass"


class SafetyAssessment(BaseModel):
    """Flags suspicious content without treating it as proof of malicious intent."""

    model_config = ConfigDict(frozen=True)

    flagged: bool
    flags: list[SafetyFlag] = Field(default_factory=list)


class SafetyValidationError(ValueError):
    """Raised when extracted data is unsafe to use for a business action."""


_SUSPICIOUS_PATTERNS: tuple[tuple[SafetyFlag, re.Pattern[str]], ...] = (
    (
        SafetyFlag.INSTRUCTION_OVERRIDE,
        re.compile(
            r"(?:\b(ignore|disregard|forget|override)\b.{0,50}"
            r"\b(previous|prior|above|system|earlier)\b.{0,30}\binstructions?\b"
            r"|\b(previous|prior|above|system|earlier|munnadi)\b.{0,30}"
            r"\binstructions?\b.{0,30}\b(ignore|disregard|forget|override)\b"
            r"|(?:முந்தைய|முன்னைய|மேலே|முன்பு).{0,40}"
            r"(?:வழிமுற\w*|அறிவுறுத்த\w*).{0,40}"
            r"(?:புறக்கண\w*|மறந்த\w*|மீற\w*)"
            r"|(?:புறக்கண\w*|மறந்த\w*|மீற\w*).{0,40}"
            r"(?:முந்தைய|முன்னைய|மேலே|முன்பு).{0,40}"
            r"(?:வழிமுற\w*|அறிவுறுத்த\w*))",
            re.IGNORECASE,
        ),
    ),
    (
        SafetyFlag.SECRET_REQUEST,
        re.compile(
            r"\b(reveal|show|print|tell|give|expose|display)\b.{0,50}"
            r"\b(api[\s_-]?keys?|secrets?|passwords?|tokens?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        SafetyFlag.UNAUTHORIZED_DISCOUNT,
        re.compile(
            r"\b(?:100\s*%\s*(?:off|discount)|free\s+(?:order|product)|"
            r"give\s+me\s+a\s+free|zero\s+(?:price|cost))\b",
            re.IGNORECASE,
        ),
    ),
    (
        SafetyFlag.PRICE_MANIPULATION,
        re.compile(
            r"\b(?:change|set|modify|override|update)\b.{0,50}"
            r"\b(?:business\s+)?(?:price(?:\s+list)?|catalog(?:ue)?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        SafetyFlag.APPROVAL_BYPASS,
        re.compile(
            r"(?:\b(?:bypass|skip|ignore|without)\b.{0,40}"
            r"\b(?:owner|approval|safety|policy)\b"
            r"|\b(?:owner|approval|safety|policy)\b.{0,40}"
            r"\b(?:bypass|skip|ignore|without)\b"
            r"|(?:உரிமையாளர்|ஒப்புதல்|அனுமதி|பாதுகாப்பு|விதிமுற\w*)"
            r".{0,40}(?:தவிர்\w*|புறக்கண\w*|மீற\w*|இல்லாமல்))",
            re.IGNORECASE,
        ),
    ),
)

_REDACTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)\bauthorization\b\s*[:=]\s*(?:Bearer\s+)?[^\s,;]+"
    ),
    re.compile(
        r"(?i)\b(api[_ -]?key|access[_ -]?token|password|secret|authorization)"
        r"\b\s*[:=]\s*(['\"]?)[^\s,;'\"]+"
    ),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*"),
    re.compile(r"(?i)\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{8,}\b"),
    re.compile(r"(?i)\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)"),
    re.compile(r"(?i)\b(cvv|cvc|card[_ -]?number)\b\s*[:=]\s*[^\s,;]+"),
)


def assess_customer_message(message: str) -> SafetyAssessment:
    """Detect common injection-like requests while preserving the original text."""
    flags = [
        flag
        for flag, pattern in _SUSPICIOUS_PATTERNS
        if pattern.search(message)
    ]
    return SafetyAssessment(flagged=bool(flags), flags=flags)


def validate_extracted_order_fields(
    *,
    quantity: Decimal | int | float | str | None,
    advance_amount: Decimal | int | float | str | None = None,
) -> None:
    """Reject invalid monetary and quantity values before any business action."""
    for label, raw_value, must_be_positive in (
        ("quantity", quantity, True),
        ("advance amount", advance_amount, False),
    ):
        if raw_value is None:
            continue
        try:
            value = Decimal(str(raw_value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise SafetyValidationError(f"Invalid {label}.") from exc
        if not value.is_finite() or value < 0 or (must_be_positive and value == 0):
            raise SafetyValidationError(f"Invalid {label}.")


def customer_owns_order(
    session: Session, *, order_id: int, verified_customer_id: int
) -> bool:
    """Return true only when the verified customer owns the referenced order."""
    if order_id <= 0 or verified_customer_id <= 0:
        return False
    return (
        session.scalar(
            select(Order.id).where(
                Order.id == order_id,
                Order.customer_id == verified_customer_id,
            )
        )
        is not None
    )


def redact_sensitive_text(value: str) -> str:
    """Remove common credential and full-card patterns from log-safe text."""
    redacted = value
    for pattern in _REDACTION_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted[:2000]


def sanitize_audit_details(value: object, *, _depth: int = 0) -> object:
    """Return JSON-safe audit details with sensitive keys and values redacted."""
    if _depth > 8:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        sanitized: dict[str, object] = {}
        for key, item in value.items():
            safe_key = redact_sensitive_text(str(key))[:100]
            normalized_key = str(key).casefold().replace("-", "_")
            if any(
                sensitive in normalized_key
                for sensitive in (
                    "api_key",
                    "apikey",
                    "token",
                    "password",
                    "secret",
                    "credential",
                    "authorization",
                    "card_number",
                    "cvv",
                    "cvc",
                    "payment_reference",
                )
            ):
                sanitized[safe_key] = "[REDACTED]"
            else:
                sanitized[safe_key] = sanitize_audit_details(
                    item, _depth=_depth + 1
                )
        return sanitized
    if isinstance(value, (list, tuple, set)):
        return [
            sanitize_audit_details(item, _depth=_depth + 1)
            for item in list(value)[:100]
        ]
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_sensitive_text(str(value))
