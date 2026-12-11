"""Shared business-timezone helpers for scheduled services."""

import os
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class TimezoneConfigurationError(ValueError):
    """Raised when the configured business timezone is invalid."""


def business_timezone() -> ZoneInfo:
    """Return the configured IANA business timezone, failing explicitly."""
    timezone_name = os.getenv("ORDERPILOT_BUSINESS_TIMEZONE", "Asia/Kolkata").strip()
    try:
        return ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise TimezoneConfigurationError(
            "ORDERPILOT_BUSINESS_TIMEZONE must name a supported IANA timezone."
        ) from None


def as_business_datetime(
    value: datetime | None, timezone_value: ZoneInfo
) -> datetime:
    if value is None:
        return datetime.now(timezone_value)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone_value)
    return value.astimezone(timezone_value)


def as_utc_naive(value: datetime) -> datetime:
    """Convert aware datetimes to SQLite-friendly naive UTC values."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def local_day_bounds(
    target_date: date, timezone_value: ZoneInfo
) -> tuple[datetime, datetime]:
    start = datetime.combine(target_date, time.min, tzinfo=timezone_value)
    end = datetime.combine(target_date + timedelta(days=1), time.min, tzinfo=timezone_value)
    return as_utc_naive(start), as_utc_naive(end)
