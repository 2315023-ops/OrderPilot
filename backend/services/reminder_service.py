"""Owner-controlled payment and delivery reminder workflows."""

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from agent.safety import redact_sensitive_text
from automation.time_utils import (
    as_business_datetime,
    as_utc_naive,
    business_timezone,
    local_day_bounds,
)
from backend.models import (
    AgentSetting,
    Approval,
    Order,
    Reminder,
    TelegramIdentityLink,
)
from backend.services.audit_service import add_audit_event
from backend.services.authorization_service import (
    ActorPrincipal,
    require_owner,
)
from integrations.telegram_bot import (
    TelegramAPIClient,
    TelegramAPIError,
    TelegramConfigurationError,
    load_telegram_config,
)

logger = logging.getLogger(__name__)

SETTING_PREFIX = "automation."
DEFAULT_REMINDER_TIME = time(9, 0)
DEFAULT_SUMMARY_TIME = time(18, 0)
DEFAULT_QUIET_START = time(21, 0)
DEFAULT_QUIET_END = time(8, 0)
DEFAULT_MAX_REMINDERS_PER_ORDER_PER_DAY = 1
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_DELAY_MINUTES = 15
ACTIVE_ORDER_STATUSES = (
    "new",
    "awaiting_details",
    "awaiting_approval",
    "confirmed",
    "in_preparation",
    "ready",
)


class ReminderServiceError(RuntimeError):
    """Raised when reminder settings or records cannot be handled safely."""


class MessageSender(Protocol):
    def send_message(self, chat_id: str, text: str) -> int: ...


@dataclass(frozen=True)
class AutomationSettings:
    enabled: bool = False
    reminder_time: time = DEFAULT_REMINDER_TIME
    summary_time: time = DEFAULT_SUMMARY_TIME
    quiet_start: time = DEFAULT_QUIET_START
    quiet_end: time = DEFAULT_QUIET_END
    max_reminders_per_order_per_day: int = DEFAULT_MAX_REMINDERS_PER_ORDER_PER_DAY
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    retry_delay_minutes: int = DEFAULT_RETRY_DELAY_MINUTES
    timezone_name: str = "Asia/Kolkata"


@dataclass(frozen=True)
class ReminderPreview:
    order_id: int
    order_number: str
    reminder_type: str
    channel: str
    message: str
    eligible: bool
    reason: str
    amount: Decimal | None = None


@dataclass(frozen=True)
class ReminderRunResult:
    created: int
    sent: int
    pending: int
    failed: int
    cancelled: int
    skipped: int
    enabled: bool


def _time_setting(value: str | None, default: time) -> time:
    if value is None:
        return default
    try:
        parsed = time.fromisoformat(value)
    except ValueError as exc:
        raise ReminderServiceError("A stored automation time is invalid.") from exc
    if parsed.tzinfo is not None or parsed.second or parsed.microsecond:
        raise ReminderServiceError("A stored automation time is invalid.")
    return parsed


def _read_automation_settings(session: Session) -> AutomationSettings:
    try:
        rows = session.scalars(
            select(AgentSetting).where(AgentSetting.setting_key.like(f"{SETTING_PREFIX}%"))
        ).all()
    except SQLAlchemyError as exc:
        raise ReminderServiceError("Unable to load automation settings.") from exc
    values = {row.setting_key.removeprefix(SETTING_PREFIX): row.setting_value for row in rows}

    def read_integer(key: str, default: int, lower: int, upper: int) -> int:
        raw = values.get(key)
        if raw is None:
            return default
        try:
            parsed = int(raw)
        except (ValueError, TypeError) as exc:
            raise ReminderServiceError("A stored automation setting is invalid.") from exc
        if not lower <= parsed <= upper:
            raise ReminderServiceError("A stored automation setting is out of range.")
        return parsed

    enabled_value = values.get("enabled", "false").strip().casefold()
    if enabled_value not in {"true", "false"}:
        raise ReminderServiceError("A stored automation setting is invalid.")
    timezone_value = business_timezone()
    quiet_start = _time_setting(values.get("quiet_start"), DEFAULT_QUIET_START)
    quiet_end = _time_setting(values.get("quiet_end"), DEFAULT_QUIET_END)
    if quiet_start == quiet_end:
        raise ReminderServiceError("Quiet hours must have different start and end times.")

    return AutomationSettings(
        enabled=enabled_value == "true",
        reminder_time=_time_setting(values.get("reminder_time"), DEFAULT_REMINDER_TIME),
        summary_time=_time_setting(values.get("summary_time"), DEFAULT_SUMMARY_TIME),
        quiet_start=quiet_start,
        quiet_end=quiet_end,
        max_reminders_per_order_per_day=read_integer(
            "max_per_order_per_day",
            DEFAULT_MAX_REMINDERS_PER_ORDER_PER_DAY,
            1,
            10,
        ),
        max_attempts=read_integer("max_attempts", DEFAULT_MAX_ATTEMPTS, 1, 5),
        retry_delay_minutes=read_integer(
            "retry_delay_minutes", DEFAULT_RETRY_DELAY_MINUTES, 1, 1440
        ),
        timezone_name=str(timezone_value),
    )


def get_automation_settings(
    session: Session, *, actor: ActorPrincipal
) -> AutomationSettings:
    """Read automation settings after checking the caller is the owner."""
    require_owner(actor)
    return _read_automation_settings(session)


def update_automation_settings(
    session: Session,
    *,
    actor: ActorPrincipal,
    enabled: bool,
    reminder_time: time | str,
    summary_time: time | str,
    quiet_start: time | str,
    quiet_end: time | str,
    max_reminders_per_order_per_day: int,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retry_delay_minutes: int = DEFAULT_RETRY_DELAY_MINUTES,
) -> AutomationSettings:
    """Persist validated non-secret automation settings for an authenticated owner."""
    owner = require_owner(actor)

    def parse_time(value: time | str) -> time:
        parsed = time.fromisoformat(value) if isinstance(value, str) else value
        if (
            not isinstance(parsed, time)
            or parsed.tzinfo is not None
            or parsed.second
            or parsed.microsecond
        ):
            raise ReminderServiceError("Automation times must use HH:MM.")
        return parsed

    reminder_at = parse_time(reminder_time)
    summary_at = parse_time(summary_time)
    quiet_from = parse_time(quiet_start)
    quiet_until = parse_time(quiet_end)
    if quiet_from == quiet_until:
        raise ReminderServiceError("Quiet hours must have different start and end times.")
    if not 1 <= max_reminders_per_order_per_day <= 10:
        raise ReminderServiceError("Daily reminders per order must be between 1 and 10.")
    if not 1 <= max_attempts <= 5:
        raise ReminderServiceError("Retry attempts must be between 1 and 5.")
    if not 1 <= retry_delay_minutes <= 1440:
        raise ReminderServiceError("Retry delay must be between 1 and 1440 minutes.")
    if not isinstance(enabled, bool):
        raise ReminderServiceError("Automation enabled must be a boolean value.")
    business_timezone()
    values = {
        "enabled": str(enabled).lower(),
        "reminder_time": reminder_at.strftime("%H:%M"),
        "summary_time": summary_at.strftime("%H:%M"),
        "quiet_start": quiet_from.strftime("%H:%M"),
        "quiet_end": quiet_until.strftime("%H:%M"),
        "max_per_order_per_day": str(max_reminders_per_order_per_day),
        "max_attempts": str(max_attempts),
        "retry_delay_minutes": str(retry_delay_minutes),
    }

    try:
        for key, value in values.items():
            setting_key = f"{SETTING_PREFIX}{key}"
            row = session.scalar(
                select(AgentSetting).where(AgentSetting.setting_key == setting_key)
            )
            if row is None:
                session.add(
                    AgentSetting(setting_key=setting_key, setting_value=value)
                )
            else:
                row.setting_value = value
        add_audit_event(
            session,
            event_type="automation_settings_changed",
            entity_type="automation",
            entity_id="settings",
            action="update_automation_settings",
            result="success",
            actor_id=owner.actor_id,
            actor_role=owner.role.value,
            approval_status="approved",
            approver_id=owner.actor_id,
            details={"updated_settings": sorted(values)},
        )
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        raise ReminderServiceError("Unable to save automation settings.") from exc
    return _read_automation_settings(session)


def is_quiet_hours(moment: datetime, settings: AutomationSettings) -> bool:
    local_time = moment.timetz().replace(tzinfo=None)
    if settings.quiet_start < settings.quiet_end:
        return settings.quiet_start <= local_time < settings.quiet_end
    return local_time >= settings.quiet_start or local_time < settings.quiet_end


def _next_allowed_time(moment: datetime, settings: AutomationSettings) -> datetime:
    timezone_value = business_timezone()
    local_moment = as_business_datetime(moment, timezone_value)
    quiet_end = settings.quiet_end
    if settings.quiet_start > settings.quiet_end and local_moment.time() >= settings.quiet_start:
        target_day = local_moment.date() + timedelta(days=1)
    else:
        target_day = local_moment.date()
    return datetime.combine(target_day, quiet_end, tzinfo=timezone_value)


def _telegram_config():
    try:
        return load_telegram_config(require_enabled=False)
    except TelegramConfigurationError:
        return None


def _customer_link(session: Session, customer_id: int) -> TelegramIdentityLink | None:
    return session.scalar(
        select(TelegramIdentityLink).where(
            TelegramIdentityLink.customer_id == customer_id,
            TelegramIdentityLink.link_status == "linked",
        )
    )


def _language_code(value: str | None) -> str:
    normalized = (value or "en").strip().casefold()
    if normalized in {"ta", "tamil"}:
        return "ta"
    if normalized in {"tanglish", "ta-en"}:
        return "tanglish"
    return "en"


def _customer_message(order: Order, reminder_type: str) -> str:
    amount = f"{order.balance_amount:,.2f}"
    language = _language_code(order.customer.preferred_language)
    if reminder_type == "delivery_tomorrow":
        date_text = order.delivery_date.isoformat() if order.delivery_date else ""
        if language == "ta":
            return (
                f"நினைவூட்டல்: உங்கள் ஆர்டர் {order.order_number} "
                f"{date_text} அன்று டெலிவரி செய்ய திட்டமிடப்பட்டுள்ளது."
            )
        if language == "tanglish":
            return (
                f"Reminder: order {order.order_number} {date_text} "
                "delivery-ku schedule pannirukkom."
            )
        return (
            f"Reminder: order {order.order_number} is scheduled for delivery "
            f"on {date_text}."
        )
    if language == "ta":
        return (
            f"உங்கள் ஆர்டர் {order.order_number}க்கு ₹{amount} நிலுவையில் உள்ளது. "
            "ஏற்கனவே செலுத்தியிருந்தால் இந்த நினைவூட்டலைப் புறக்கணிக்கவும்."
        )
    if language == "tanglish":
        return (
            f"Order {order.order_number}-ku ₹{amount} balance pending irukku. "
            "Already paid na indha reminder-ai ignore pannunga."
        )
    return (
        f"Order {order.order_number} has an outstanding balance of ₹{amount}. "
        "If you have already paid, please disregard this reminder."
    )


def _owner_message(order: Order, reminder_type: str) -> str:
    descriptions = {
        "owner_missing_details": "delivery details are incomplete",
        "owner_overdue_delivery": "delivery date is overdue",
        "owner_pending_approval": "order is awaiting approval",
    }
    return (
        f"OrderPilot owner alert: order {order.order_number} "
        f"{descriptions.get(reminder_type, 'requires attention')}."
    )


def _candidate_records(session: Session, now: datetime) -> list[tuple[Order, str, str]]:
    timezone_value = business_timezone()
    local_now = as_business_datetime(now, timezone_value)
    today = local_now.date()
    tomorrow = today + timedelta(days=1)
    orders = session.scalars(
        select(Order)
        .options(joinedload(Order.customer), joinedload(Order.product))
        .where(Order.order_status != "cancelled")
    ).unique().all()
    pending_approval_order_ids = set(
        session.scalars(
            select(Approval.order_id).where(
                Approval.approval_status == "pending",
                Approval.order_id.is_not(None),
            )
        ).all()
    )
    candidates: list[tuple[Order, str, str]] = []
    for order in orders:
        if order.balance_amount > 0 and order.payment_status != "refunded":
            reminder_type = (
                "payment_due"
                if order.payment_status == "pending"
                else "outstanding_balance"
            )
            candidates.append((order, reminder_type, f"{reminder_type}:{order.id}:{today}"))
        if (
            order.order_status in ACTIVE_ORDER_STATUSES
            and order.delivery_date == tomorrow
        ):
            candidates.append(
                (
                    order,
                    "delivery_tomorrow",
                    f"delivery_tomorrow:{order.id}:{tomorrow}",
                )
            )
        if order.order_status in ACTIVE_ORDER_STATUSES:
            if (
                order.order_status == "awaiting_details"
                or not order.delivery_date
                or not (order.delivery_address or "").strip()
            ):
                candidates.append(
                    (
                        order,
                        "owner_missing_details",
                        f"owner_missing_details:{order.id}:{today}",
                    )
                )
            if (
                order.order_status == "awaiting_approval"
                or order.id in pending_approval_order_ids
            ):
                candidates.append(
                    (
                        order,
                        "owner_pending_approval",
                        f"owner_pending_approval:{order.id}:{today}",
                    )
                )
            if order.delivery_date and order.delivery_date < today:
                candidates.append(
                    (
                        order,
                        "owner_overdue_delivery",
                        f"owner_overdue_delivery:{order.id}:{today}",
                    )
                )
    return candidates


def _is_candidate_still_valid(
    session: Session,
    order: Order,
    reminder_type: str,
    now: datetime,
) -> bool:
    if order.order_status == "cancelled":
        return False
    timezone_value = business_timezone()
    today = as_business_datetime(now, timezone_value).date()
    if reminder_type in {"payment_due", "outstanding_balance"}:
        expected_type = (
            "payment_due"
            if order.payment_status == "pending"
            else "outstanding_balance"
        )
        return (
            order.payment_status != "refunded"
            and order.balance_amount > 0
            and expected_type == reminder_type
        )
    if reminder_type == "delivery_tomorrow":
        return (
            order.order_status in ACTIVE_ORDER_STATUSES
            and order.delivery_date == today + timedelta(days=1)
        )
    if reminder_type == "owner_missing_details":
        return order.order_status in ACTIVE_ORDER_STATUSES and (
            order.order_status == "awaiting_details"
            or not order.delivery_date
            or not (order.delivery_address or "").strip()
        )
    if reminder_type == "owner_pending_approval":
        return order.order_status == "awaiting_approval" or session.scalar(
            select(Approval.id).where(
                Approval.order_id == order.id,
                Approval.approval_status == "pending",
            )
        ) is not None
    if reminder_type == "owner_overdue_delivery":
        return (
            order.order_status in ACTIVE_ORDER_STATUSES
            and order.delivery_date is not None
            and order.delivery_date < today
        )
    return False


def _reminder_channel(reminder_type: str) -> str:
    return "owner_telegram" if reminder_type.startswith("owner_") else "telegram"


def _preview_record(
    session: Session,
    order: Order,
    reminder_type: str,
    reminder_key: str,
    now: datetime,
    settings: AutomationSettings,
    telegram_config,
) -> ReminderPreview:
    channel = _reminder_channel(reminder_type)
    message = (
        _owner_message(order, reminder_type)
        if channel == "owner_telegram"
        else _customer_message(order, reminder_type)
    )
    amount = (
        order.balance_amount
        if reminder_type in {"payment_due", "outstanding_balance"}
        else None
    )
    if is_quiet_hours(as_business_datetime(now, business_timezone()), settings):
        return ReminderPreview(
            order.id, order.order_number, reminder_type, channel, message, False,
            "Quiet hours are active.", amount
        )
    if telegram_config is None or not telegram_config.enabled or not telegram_config.configured:
        return ReminderPreview(
            order.id, order.order_number, reminder_type, channel, message, False,
            "Telegram is not enabled and fully configured; this stays pending.", amount
        )
    if channel == "telegram" and _customer_link(session, order.customer_id) is None:
        return ReminderPreview(
            order.id, order.order_number, reminder_type, channel, message, False,
            "No owner-verified Telegram identity is linked to this customer.", amount
        )
    if channel == "owner_telegram" and not telegram_config.owner_chat_id:
        return ReminderPreview(
            order.id, order.order_number, reminder_type, channel, message, False,
            "The verified owner chat is not configured.", amount
        )
    return ReminderPreview(
        order.id, order.order_number, reminder_type, channel, message, True,
        f"Ready to send after owner-authorized run ({reminder_key}).", amount
    )


def preview_reminders(
    session: Session,
    *,
    actor: ActorPrincipal,
    now: datetime | None = None,
) -> list[ReminderPreview]:
    """Preview actual eligible records; does not create records or send messages."""
    require_owner(actor)
    timezone_value = business_timezone()
    moment = as_business_datetime(now, timezone_value)
    settings = _read_automation_settings(session)
    telegram_config = _telegram_config()
    return [
        _preview_record(
            session, order, reminder_type, key, moment, settings, telegram_config
        )
        for order, reminder_type, key in _candidate_records(session, moment)
    ]


def simulate_reminder_preview() -> ReminderPreview:
    """Return a synthetic, explicitly local preview without database or network I/O."""
    return ReminderPreview(
        order_id=0,
        order_number="DEMO-ONLY",
        reminder_type="payment_due",
        channel="simulated",
        message=(
            "SIMULATION ONLY: a sample order has an outstanding balance. "
            "No database records were created. No Telegram message was sent."
        ),
        eligible=False,
        reason="Synthetic preview only; no real customer or order was accessed.",
        amount=Decimal("25.00"),
    )


def _ensure_reminder(
    session: Session,
    order: Order,
    reminder_type: str,
    reminder_key: str,
    now: datetime,
) -> tuple[Reminder, bool]:
    existing = session.scalar(
        select(Reminder).where(Reminder.reminder_key == reminder_key)
    )
    if existing is not None:
        return existing, False
    permanent_failure = session.scalar(
        select(Reminder).where(
            Reminder.order_id == order.id,
            Reminder.reminder_type == reminder_type,
            Reminder.delivery_status == "failed",
            Reminder.status == "failed",
        )
    )
    if permanent_failure is not None:
        return permanent_failure, False
    older_pending = session.scalar(
        select(Reminder).where(
            Reminder.order_id == order.id,
            Reminder.reminder_type == reminder_type,
            Reminder.reminder_key.is_not(None),
            Reminder.delivery_status.in_(("pending", "retry", "sending")),
            Reminder.status.in_(("scheduled", "failed")),
        )
    )
    if older_pending is not None:
        return older_pending, False
    record = Reminder(
        order_id=order.id,
        reminder_type=reminder_type,
        reminder_key=reminder_key,
        delivery_channel=_reminder_channel(reminder_type),
        delivery_status="pending",
        scheduled_at=as_utc_naive(now),
        status="scheduled",
    )
    try:
        with session.begin_nested():
            session.add(record)
            session.flush()
    except IntegrityError:
        existing = session.scalar(
            select(Reminder).where(Reminder.reminder_key == reminder_key)
        )
        if existing is None:
            raise ReminderServiceError("A reminder could not be safely deduplicated.")
        return existing, False
    return record, True


def _resolve_recipient(
    session: Session,
    reminder: Reminder,
    config,
) -> str | None:
    if not config or not config.enabled or not config.configured:
        return None
    if reminder.delivery_channel == "owner_telegram":
        return config.owner_chat_id
    order = session.get(Order, reminder.order_id)
    if order is None:
        return None
    link = _customer_link(session, order.customer_id)
    return link.chat_id if link is not None else None


def _daily_customer_attempt_count(
    session: Session, order_id: int, now: datetime, *, exclude_reminder_id: int
) -> int:
    timezone_value = business_timezone()
    local_now = as_business_datetime(now, timezone_value)
    start, end = local_day_bounds(local_now.date(), timezone_value)
    return int(
        session.scalar(
            select(func.count(Reminder.id)).where(
                Reminder.order_id == order_id,
                Reminder.id != exclude_reminder_id,
                Reminder.delivery_channel == "telegram",
                Reminder.last_attempt_at >= start,
                Reminder.last_attempt_at < end,
            )
        )
        or 0
    )


def _write_attempt_result(
    session: Session,
    reminder: Reminder,
    *,
    result: str,
    actor: ActorPrincipal | None,
    error: TelegramAPIError | None = None,
    now: datetime,
    settings: AutomationSettings,
) -> None:
    if error is None:
        reminder.status = "sent"
        reminder.delivery_status = "sent"
        reminder.sent_at = as_utc_naive(now)
        reminder.failure_reason = None
        reminder.next_retry_at = None
    else:
        reminder.status = "failed"
        retryable = error.retryable and reminder.attempt_count < settings.max_attempts
        reminder.delivery_status = "retry" if retryable else "failed"
        safe_reason = redact_sensitive_text(str(error))
        reminder.failure_reason = safe_reason[:500]
        if retryable:
            delay = max(
                settings.retry_delay_minutes * 60,
                error.retry_after_seconds or 0,
            )
            reminder.next_retry_at = as_utc_naive(
                now + timedelta(seconds=delay)
            )
        else:
            reminder.next_retry_at = None
    add_audit_event(
        session,
        event_type="reminder_delivery",
        entity_type="reminder",
        entity_id=reminder.id,
        action="send_reminder",
        result=result,
        actor_id=actor.actor_id if actor else "automation:scheduler",
        actor_role=actor.role.value if actor else "agent",
        approval_status="not_required",
        error_category=type(error).__name__ if error else None,
        details={
            "order_id": reminder.order_id,
            "reminder_type": reminder.reminder_type,
            "delivery_channel": reminder.delivery_channel,
            "attempt_count": reminder.attempt_count,
            "delivery_confirmed": error is None,
        },
    )


def run_reminder_check(
    session: Session,
    *,
    actor: ActorPrincipal | None,
    now: datetime | None = None,
    telegram_client: MessageSender | None = None,
    create_candidates: bool = True,
) -> ReminderRunResult:
    """Queue due reminders and send only via configured, verified Telegram routes."""
    if actor is not None:
        require_owner(actor)
    settings = _read_automation_settings(session)
    if actor is None and not settings.enabled:
        return ReminderRunResult(0, 0, 0, 0, 0, 0, False)
    timezone_value = business_timezone()
    moment = as_business_datetime(now, timezone_value)
    moment_utc = moment.astimezone(timezone.utc)
    config = _telegram_config()
    client = telegram_client
    if client is None and config and config.enabled and config.configured and config.bot_token:
        client = TelegramAPIClient(config.bot_token)

    created = 0
    if create_candidates:
        for order, reminder_type, reminder_key in _candidate_records(session, moment):
            _, was_created = _ensure_reminder(
                session, order, reminder_type, reminder_key, moment_utc
            )
            created += int(was_created)
    session.commit()

    due_predicate = (
        (Reminder.next_retry_at.is_(None))
        | (Reminder.next_retry_at <= as_utc_naive(moment_utc))
    )
    pending_rows = session.scalars(
        select(Reminder)
        .where(
            Reminder.reminder_key.is_not(None),
            Reminder.delivery_status.in_(("pending", "retry")),
            Reminder.status.in_(("scheduled", "failed")),
            due_predicate,
        )
        .order_by(Reminder.scheduled_at, Reminder.id)
    ).all()
    sent = pending = failed = cancelled = skipped = 0

    for reminder in pending_rows:
        order = session.scalar(
            select(Order)
            .options(joinedload(Order.customer), joinedload(Order.product))
            .where(Order.id == reminder.order_id)
        )
        if order is None or not _is_candidate_still_valid(
            session, order, reminder.reminder_type, moment
        ):
            reminder.status = "cancelled"
            reminder.delivery_status = "cancelled"
            reminder.next_retry_at = None
            cancelled += 1
            session.commit()
            continue
        if is_quiet_hours(moment, settings):
            reminder.next_retry_at = as_utc_naive(
                _next_allowed_time(moment, settings)
            )
            pending += 1
            session.commit()
            continue
        recipient = _resolve_recipient(session, reminder, config)
        if recipient is None or client is None:
            reminder.delivery_status = "pending"
            reminder.status = "scheduled"
            pending += 1
            session.commit()
            continue
        if reminder.delivery_channel == "telegram":
            attempts_today = _daily_customer_attempt_count(
                session,
                reminder.order_id,
                moment,
                exclude_reminder_id=reminder.id,
            )
            if attempts_today >= settings.max_reminders_per_order_per_day:
                reminder.next_retry_at = as_utc_naive(
                    datetime.combine(
                        moment.date() + timedelta(days=1),
                        settings.reminder_time,
                        tzinfo=timezone_value,
                    )
                )
                pending += 1
                session.commit()
                continue
        expected_status = reminder.delivery_status
        claimed = session.execute(
            update(Reminder)
            .where(
                Reminder.id == reminder.id,
                Reminder.delivery_status == expected_status,
                Reminder.status.in_(("scheduled", "failed")),
            )
            .values(
                delivery_status="sending",
                status="scheduled",
                attempt_count=Reminder.attempt_count + 1,
                last_attempt_at=as_utc_naive(moment_utc),
                next_retry_at=None,
                failure_reason=None,
            )
        )
        if claimed.rowcount != 1:
            skipped += 1
            session.rollback()
            continue
        session.commit()
        session.refresh(reminder)
        message = (
            _owner_message(order, reminder.reminder_type)
            if reminder.delivery_channel == "owner_telegram"
            else _customer_message(order, reminder.reminder_type)
        )
        try:
            confirmed_message_id = client.send_message(recipient, message)
            if not isinstance(confirmed_message_id, int) or confirmed_message_id <= 0:
                raise TelegramAPIError(
                    "Telegram did not confirm delivery of the reminder."
                )
        except TelegramAPIError as exc:
            reminder.delivery_status = "retry" if (
                exc.retryable and reminder.attempt_count < settings.max_attempts
            ) else "failed"
            _write_attempt_result(
                session,
                reminder,
                result="failure",
                actor=actor,
                error=exc,
                now=moment_utc,
                settings=settings,
            )
            failed += 1
            session.commit()
            continue
        reminder.delivery_status = "sent"
        _write_attempt_result(
            session,
            reminder,
            result="success",
            actor=actor,
            now=moment_utc,
            settings=settings,
        )
        sent += 1
        session.commit()

    result = ReminderRunResult(
        created=created,
        sent=sent,
        pending=pending,
        failed=failed,
        cancelled=cancelled,
        skipped=skipped,
        enabled=settings.enabled,
    )
    add_audit_event(
        session,
        event_type="reminder_check",
        entity_type="automation",
        entity_id=moment.date().isoformat(),
        action="run_reminder_check",
        result="success",
        actor_id=actor.actor_id if actor else "automation:scheduler",
        actor_role=actor.role.value if actor else "agent",
        approval_status="approved" if actor else "not_required",
        approver_id=actor.actor_id if actor else None,
        details={
            "created": result.created,
            "sent": result.sent,
            "pending": result.pending,
            "failed": result.failed,
            "cancelled": result.cancelled,
            "skipped": result.skipped,
            "automation_enabled": result.enabled,
        },
    )
    session.commit()
    return result


def list_reminders(
    session: Session,
    *,
    actor: ActorPrincipal,
    status: str | None = None,
    limit: int = 100,
) -> list[Reminder]:
    """Return reminder history only to an authenticated owner."""
    require_owner(actor)
    bounded_limit = max(1, min(limit, 500))
    query = select(Reminder).options(joinedload(Reminder.order))
    if status is not None:
        if status not in {"scheduled", "sent", "failed", "cancelled"}:
            raise ReminderServiceError("Reminder status filter is invalid.")
        query = query.where(Reminder.status == status)
    return list(
        session.scalars(
            query.order_by(Reminder.created_at.desc(), Reminder.id.desc()).limit(
                bounded_limit
            )
        ).unique().all()
    )


def reminder_counts(session: Session, *, actor: ActorPrincipal) -> dict[str, int]:
    """Return owner-only status counts for the automation dashboard."""
    require_owner(actor)
    counts = {
        status: int(
            session.scalar(
                select(func.count(Reminder.id)).where(Reminder.status == status)
            )
            or 0
        )
        for status in ("scheduled", "sent", "failed")
    }
    return counts
