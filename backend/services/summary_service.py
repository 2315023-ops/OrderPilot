"""Accurate daily business summaries and owner-only Telegram delivery."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from automation.time_utils import (
    as_business_datetime,
    as_utc_naive,
    business_timezone,
    local_day_bounds,
)
from agent.safety import redact_sensitive_text
from backend.database import SessionLocal
from backend.models import (
    Approval,
    DailyBusinessSummaryRecord,
    Order,
    Payment,
    TelegramInboundMessage,
)
from backend.services.audit_service import add_audit_event
from backend.services.authorization_service import ActorPrincipal, require_owner
from backend.services.reminder_service import (
    MessageSender,
    _next_allowed_time,
    _read_automation_settings,
    _telegram_config,
    is_quiet_hours,
)
from integrations.telegram_bot import TelegramAPIClient, TelegramAPIError

CONFIRMED_ORDER_STATUSES = ("confirmed", "in_preparation", "ready", "delivered")


class DeliverySummary(BaseModel):
    order_number: str
    product_name: str
    quantity: Decimal
    unit: str
    delivery_date: date
    delivery_time: str | None = None
    order_status: str


class DailyBusinessSummary(BaseModel):
    report_date: date
    timezone: str
    total_orders_received_today: int
    tomorrow_scheduled_deliveries: list[DeliverySummary]
    pending_approval_count: int
    orders_with_outstanding_payment: int
    advance_payments_received_today: Decimal
    completed_orders_today: int
    cancelled_orders_today: int
    confirmed_order_value: Decimal
    verified_payments_collected_today: Decimal
    outstanding_balance: Decimal
    complaints_requiring_owner_review: int
    other_unresolved_requests: int


class SummaryServiceError(RuntimeError):
    """Raised when a daily summary cannot be safely generated or stored."""


class SummaryDeliveryResult(BaseModel):
    report_date: date
    delivery_status: str
    delivery_confirmed: bool
    message: str


def _sum_amount(value: Decimal | int | float | None) -> Decimal:
    if value is None:
        return Decimal("0.00")
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _generate_summary(
    session: Session,
    *,
    report_date: date,
) -> DailyBusinessSummary:
    timezone_value = business_timezone()
    start, end = local_day_bounds(report_date, timezone_value)
    tomorrow = report_date + timedelta(days=1)
    try:
        total_orders_today = int(
            session.scalar(
                select(func.count(Order.id)).where(
                    Order.created_at >= start,
                    Order.created_at < end,
                )
            )
            or 0
        )
        tomorrow_orders = session.scalars(
            select(Order)
            .options(joinedload(Order.product))
            .where(
                Order.delivery_date == tomorrow,
                Order.order_status.not_in(("cancelled", "delivered")),
            )
            .order_by(Order.delivery_time, Order.id)
        ).unique().all()
        pending_approvals = int(
            session.scalar(
                select(func.count(Approval.id)).where(
                    Approval.approval_status == "pending"
                )
            )
            or 0
        )
        outstanding_orders = int(
            session.scalar(
                select(func.count(Order.id)).where(
                    Order.order_status != "cancelled",
                    Order.payment_status != "refunded",
                    Order.balance_amount > 0,
                )
            )
            or 0
        )
        advance_orders = session.scalars(
            select(Order)
            .options(joinedload(Order.payments))
            .where(
                Order.created_at >= start,
                Order.created_at < end,
                Order.advance_amount > 0,
            )
        ).unique().all()
        advances_today = sum(
            (
                min(
                    order.advance_amount,
                    sum(
                        (
                            payment.amount
                            for payment in order.payments
                            if payment.payment_status == "completed"
                            and start
                            <= payment.created_at.replace(tzinfo=None)
                            < end
                        ),
                        Decimal("0.00"),
                    ),
                )
                for order in advance_orders
            ),
            Decimal("0.00"),
        )
        collected_today = session.scalar(
            select(func.sum(Payment.amount))
            .where(
                Payment.payment_status == "completed",
                Payment.created_at >= start,
                Payment.created_at < end,
            )
        )
        completed_today = int(
            session.scalar(
                select(func.count(Order.id)).where(
                    Order.order_status == "delivered",
                    Order.updated_at >= start,
                    Order.updated_at < end,
                )
            )
            or 0
        )
        cancelled_today = int(
            session.scalar(
                select(func.count(Order.id)).where(
                    Order.order_status == "cancelled",
                    Order.updated_at >= start,
                    Order.updated_at < end,
                )
            )
            or 0
        )
        confirmed_value = session.scalar(
            select(func.sum(Order.total_amount)).where(
                Order.order_status.in_(CONFIRMED_ORDER_STATUSES)
            )
        )
        outstanding_balance = session.scalar(
            select(func.sum(Order.balance_amount)).where(
                Order.order_status != "cancelled",
                Order.payment_status != "refunded",
                Order.balance_amount > 0,
            )
        )
        owner_review_messages = session.execute(
            select(
                TelegramInboundMessage.id,
                TelegramInboundMessage.workflow_intent,
            ).where(TelegramInboundMessage.workflow_status == "awaiting_owner")
        ).all()
        processing_error_ids = set(
            session.scalars(
                select(TelegramInboundMessage.id).where(
                    TelegramInboundMessage.processing_status == "failed"
                )
            ).all()
        )
    except SQLAlchemyError as exc:
        raise SummaryServiceError("Unable to calculate the daily business summary.") from exc

    deliveries = [
        DeliverySummary(
            order_number=order.order_number,
            product_name=order.product.name,
            quantity=order.quantity,
            unit=order.unit,
            delivery_date=order.delivery_date,
            delivery_time=(
                order.delivery_time.strftime("%H:%M")
                if order.delivery_time is not None
                else None
            ),
            order_status=order.order_status,
        )
        for order in tomorrow_orders
        if order.delivery_date is not None
    ]
    complaint_ids = {
        message_id
        for message_id, intent in owner_review_messages
        if (intent or "").casefold() == "complaint"
    }
    owner_review_ids = {message_id for message_id, _ in owner_review_messages}
    complaints = len(complaint_ids)
    unresolved_other_ids = (
        (owner_review_ids - complaint_ids) | processing_error_ids
    )
    unresolved_other = len(unresolved_other_ids)

    return DailyBusinessSummary(
        report_date=report_date,
        timezone=str(timezone_value),
        total_orders_received_today=total_orders_today,
        tomorrow_scheduled_deliveries=deliveries,
        pending_approval_count=pending_approvals,
        orders_with_outstanding_payment=outstanding_orders,
        advance_payments_received_today=_sum_amount(advances_today),
        completed_orders_today=completed_today,
        cancelled_orders_today=cancelled_today,
        confirmed_order_value=_sum_amount(confirmed_value),
        verified_payments_collected_today=_sum_amount(collected_today),
        outstanding_balance=_sum_amount(outstanding_balance),
        complaints_requiring_owner_review=complaints,
        other_unresolved_requests=unresolved_other,
    )


def generate_daily_summary(
    session: Session,
    *,
    actor: ActorPrincipal,
    report_date: date | None = None,
    now: datetime | None = None,
) -> DailyBusinessSummary:
    """Generate an owner-only report using persisted orders, payments, and requests."""
    require_owner(actor)
    timezone_value = business_timezone()
    target_date = report_date or as_business_datetime(now, timezone_value).date()
    return _generate_summary(session, report_date=target_date)


def _save_snapshot(
    session: Session, summary: DailyBusinessSummary, *, now: datetime
) -> DailyBusinessSummaryRecord:
    row = session.scalar(
        select(DailyBusinessSummaryRecord).where(
            DailyBusinessSummaryRecord.report_date == summary.report_date
        )
    )
    if row is None:
        row = DailyBusinessSummaryRecord(
            report_date=summary.report_date,
            summary_json=summary.model_dump_json(),
            delivery_status="pending",
            generated_at=as_utc_naive(now),
        )
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
        except IntegrityError:
            row = session.scalar(
                select(DailyBusinessSummaryRecord).where(
                    DailyBusinessSummaryRecord.report_date == summary.report_date
                )
            )
            if row is None:
                raise SummaryServiceError(
                    "The daily summary could not be deduplicated."
                )
            row.summary_json = summary.model_dump_json()
            row.generated_at = as_utc_naive(now)
    else:
        row.summary_json = summary.model_dump_json()
        row.generated_at = as_utc_naive(now)
    return row


def generate_and_save_daily_summary(
    session: Session,
    *,
    actor: ActorPrincipal,
    report_date: date | None = None,
    now: datetime | None = None,
) -> DailyBusinessSummaryRecord:
    """Generate and persist a manual dashboard preview without sending Telegram."""
    owner = require_owner(actor)
    timezone_value = business_timezone()
    moment = as_business_datetime(now, timezone_value)
    summary = _generate_summary(
        session, report_date=report_date or moment.date()
    )
    row = _save_snapshot(session, summary, now=moment.astimezone(timezone.utc))
    add_audit_event(
        session,
        event_type="daily_summary_generated",
        entity_type="daily_summary",
        entity_id=summary.report_date.isoformat(),
        action="generate_daily_summary",
        result="success",
        actor_id=owner.actor_id,
        actor_role=owner.role.value,
        approval_status="approved",
        approver_id=owner.actor_id,
        details={
            "report_date": summary.report_date.isoformat(),
            "telegram_delivery": "not_attempted",
        },
    )
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        raise SummaryServiceError("Unable to save the daily summary.") from exc
    return row


def get_latest_daily_summary(
    session: Session, *, actor: ActorPrincipal
) -> DailyBusinessSummaryRecord | None:
    require_owner(actor)
    return session.scalar(
        select(DailyBusinessSummaryRecord).order_by(
            DailyBusinessSummaryRecord.report_date.desc()
        )
    )


def render_summary_message(summary: DailyBusinessSummary) -> str:
    """Build a concise owner-only report with no customer details."""
    return (
        f"OrderPilot Daily Summary — {summary.report_date.isoformat()}\n"
        f"Orders received today: {summary.total_orders_received_today}\n"
        f"Tomorrow's deliveries: {len(summary.tomorrow_scheduled_deliveries)}\n"
        f"Pending approvals: {summary.pending_approval_count}\n"
        f"Orders with outstanding payment: {summary.orders_with_outstanding_payment}\n"
        f"Advance payments received today: ₹{summary.advance_payments_received_today:,.2f}\n"
        f"Completed today: {summary.completed_orders_today}\n"
        f"Cancelled today: {summary.cancelled_orders_today}\n"
        f"Confirmed order value: ₹{summary.confirmed_order_value:,.2f}\n"
        f"Verified payments collected today: "
        f"₹{summary.verified_payments_collected_today:,.2f}\n"
        f"Outstanding balance: ₹{summary.outstanding_balance:,.2f}\n"
        f"Complaints requiring owner review: "
        f"{summary.complaints_requiring_owner_review}\n"
        f"Other unresolved requests: {summary.other_unresolved_requests}"
    )


def _write_delivery_audit(
    session: Session,
    row: DailyBusinessSummaryRecord,
    *,
    success: bool,
    error: TelegramAPIError | None = None,
) -> None:
    add_audit_event(
        session,
        event_type="daily_summary_delivery",
        entity_type="daily_summary",
        entity_id=row.report_date.isoformat(),
        action="send_daily_summary",
        result="success" if success else "failure",
        actor_id="automation:scheduler",
        actor_role="agent",
        approval_status="not_required",
        error_category=type(error).__name__ if error else None,
        details={
            "report_date": row.report_date.isoformat(),
            "delivery_confirmed": success,
            "attempt_count": row.delivery_attempt_count,
        },
    )


def deliver_due_summaries(
    *,
    session_factory=SessionLocal,
    now: datetime | None = None,
    telegram_client: MessageSender | None = None,
) -> list[SummaryDeliveryResult]:
    """Send saved reports only to the configured owner chat, then persist outcomes."""
    timezone_value = business_timezone()
    moment = as_business_datetime(now, timezone_value)
    with session_factory() as session:
        settings = _read_automation_settings(session)
        if not settings.enabled:
            return []
        config = _telegram_config()
        if config is None or not config.enabled or not config.configured:
            return []
        client = telegram_client
        if client is None and config.bot_token:
            client = TelegramAPIClient(config.bot_token)
        if client is None or config.owner_chat_id is None:
            return []
        rows = session.scalars(
            select(DailyBusinessSummaryRecord)
            .where(
                DailyBusinessSummaryRecord.delivery_status.in_(("pending", "retry")),
                DailyBusinessSummaryRecord.report_date == moment.date(),
                DailyBusinessSummaryRecord.delivery_attempt_count
                < settings.max_attempts,
                (
                    DailyBusinessSummaryRecord.next_retry_at.is_(None)
                    | (
                        DailyBusinessSummaryRecord.next_retry_at
                        <= as_utc_naive(moment)
                    )
                ),
            )
            .order_by(DailyBusinessSummaryRecord.report_date)
        ).all()
        results: list[SummaryDeliveryResult] = []
        for row in rows:
            if is_quiet_hours(moment, settings):
                row.next_retry_at = as_utc_naive(
                    _next_allowed_time(moment, settings)
                )
                results.append(
                    SummaryDeliveryResult(
                        report_date=row.report_date,
                        delivery_status="pending",
                        delivery_confirmed=False,
                        message="Quiet hours are active; summary delivery was deferred.",
                    )
                )
                session.commit()
                continue
            expected_status = row.delivery_status
            claimed = session.execute(
                update(DailyBusinessSummaryRecord)
                .where(
                    DailyBusinessSummaryRecord.id == row.id,
                    DailyBusinessSummaryRecord.delivery_status == expected_status,
                    DailyBusinessSummaryRecord.delivery_attempt_count
                    < settings.max_attempts,
                )
                .values(
                    delivery_status="sending",
                    delivery_attempt_count=(
                        DailyBusinessSummaryRecord.delivery_attempt_count + 1
                    ),
                    next_retry_at=None,
                    failure_reason=None,
                )
            )
            if claimed.rowcount != 1:
                session.rollback()
                continue
            session.commit()
            session.refresh(row)
            summary = DailyBusinessSummary.model_validate_json(row.summary_json)
            try:
                message_id = client.send_message(
                    config.owner_chat_id,
                    render_summary_message(summary),
                )
                if not isinstance(message_id, int) or message_id <= 0:
                    raise TelegramAPIError(
                        "Telegram did not confirm delivery of the daily summary."
                    )
            except TelegramAPIError as exc:
                retryable = (
                    exc.retryable
                    and row.delivery_attempt_count < settings.max_attempts
                )
                row.delivery_status = "retry" if retryable else "failed"
                row.failure_reason = redact_sensitive_text(str(exc))[:500]
                if retryable:
                    delay = max(
                        settings.retry_delay_minutes * 60,
                        exc.retry_after_seconds or 0,
                    )
                    row.next_retry_at = as_utc_naive(
                        moment + timedelta(seconds=delay)
                    )
                _write_delivery_audit(session, row, success=False, error=exc)
                session.commit()
                results.append(
                    SummaryDeliveryResult(
                        report_date=row.report_date,
                        delivery_status=row.delivery_status,
                        delivery_confirmed=False,
                        message="Telegram did not confirm summary delivery.",
                    )
                )
                continue
            row.delivery_status = "sent"
            row.sent_at = as_utc_naive(moment)
            row.failure_reason = None
            _write_delivery_audit(session, row, success=True)
            session.commit()
            results.append(
                SummaryDeliveryResult(
                    report_date=row.report_date,
                    delivery_status="sent",
                    delivery_confirmed=True,
                    message="Telegram confirmed delivery to the configured owner chat.",
                )
            )
        return results


def generate_scheduled_summary(
    *,
    session_factory=SessionLocal,
    now: datetime | None = None,
) -> DailyBusinessSummary:
    """Persist today's actual report for the scheduler; no Telegram send here."""
    timezone_value = business_timezone()
    moment = as_business_datetime(now, timezone_value)
    with session_factory() as session:
        summary = _generate_summary(session, report_date=moment.date())
        _save_snapshot(session, summary, now=moment.astimezone(timezone.utc))
        add_audit_event(
            session,
            event_type="daily_summary_generated",
            entity_type="daily_summary",
            entity_id=summary.report_date.isoformat(),
            action="generate_daily_summary",
            result="success",
            actor_id="automation:scheduler",
            actor_role="agent",
            approval_status="not_required",
            details={"report_date": summary.report_date.isoformat()},
        )
        try:
            session.commit()
        except SQLAlchemyError as exc:
            session.rollback()
            raise SummaryServiceError(
                "Unable to persist the scheduled daily summary."
            ) from exc
        return summary
