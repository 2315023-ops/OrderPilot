from collections.abc import Iterator
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from backend.models import (
    Approval,
    AuditLog,
    Customer,
    DailyBusinessSummaryRecord,
    Order,
    Payment,
    Product,
    TelegramInboundMessage,
)
from backend.services.authorization_service import authenticate_demo_owner
from backend.services.reminder_service import update_automation_settings
from backend.services.summary_service import (
    DailyBusinessSummary,
    deliver_due_summaries,
    generate_and_save_daily_summary,
    generate_daily_summary,
)
from integrations.telegram_bot import TelegramAPIError

BOT_TOKEN = "123456789:" + "B" * 32
BUSINESS_ZONE = ZoneInfo("Asia/Kolkata")
REPORT_DATE = date(2026, 6, 2)
REPORT_NOW = datetime(2026, 6, 2, 12, 0, tzinfo=BUSINESS_ZONE)
CREATED_TODAY = datetime(2026, 6, 2, 6, 0, tzinfo=timezone.utc)


@pytest.fixture
def db_engine(tmp_path) -> Iterator[Engine]:
    engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'summary.sqlite3').as_posix()}"
    )
    initialize_database(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db_session(db_engine: Engine) -> Iterator[Session]:
    session = create_session_factory(db_engine)()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def session_factory(db_engine: Engine):
    return create_session_factory(db_engine)


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ORDERPILOT_DEMO_OWNER_PIN", "summary-test-owner")
    monkeypatch.setenv("ORDERPILOT_BUSINESS_TIMEZONE", "Asia/Kolkata")
    monkeypatch.setenv("TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "900002")
    return authenticate_demo_owner("summary-test-owner")


class FakeTelegram:
    def __init__(self, failures: list[TelegramAPIError] | None = None) -> None:
        self.failures = list(failures or [])
        self.sent: list[tuple[str, str]] = []

    def send_message(self, chat_id: str, text: str) -> int:
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append((chat_id, text))
        return 800 + len(self.sent)


def add_order(
    session: Session,
    *,
    number: str,
    status: str,
    total: Decimal,
    paid: Decimal,
    advance: Decimal = Decimal("0"),
    delivery_date: date | None = None,
    created_at: datetime = CREATED_TODAY,
    updated_at: datetime = CREATED_TODAY,
) -> Order:
    customer = Customer(name=f"Person {number}", preferred_language="en")
    product = Product(name=f"Item {number}", price=total, unit="unit")
    session.add_all((customer, product))
    session.flush()
    order = Order(
        order_number=number,
        customer_id=customer.id,
        product_id=product.id,
        quantity=Decimal("1.000"),
        unit="unit",
        delivery_date=delivery_date,
        delivery_time=time(10, 30) if delivery_date else None,
        delivery_address="Test address" if delivery_date else None,
        unit_price=total,
        total_amount=total,
        advance_amount=advance,
        paid_amount=paid,
        balance_amount=total - paid,
        payment_status=(
            "pending"
            if paid == 0
            else "paid"
            if paid == total
            else "partially_paid"
        ),
        order_status=status,
        created_at=created_at,
        updated_at=updated_at,
    )
    session.add(order)
    session.flush()
    return order


def seed_business_records(session: Session) -> None:
    tomorrow = REPORT_DATE + timedelta(days=1)
    advance_order = add_order(
        session,
        number="ORD-ADVANCE",
        status="confirmed",
        total=Decimal("100.00"),
        paid=Decimal("20.00"),
        advance=Decimal("20.00"),
        delivery_date=tomorrow,
    )
    add_order(
        session,
        number="ORD-UNPAID",
        status="new",
        total=Decimal("50.00"),
        paid=Decimal("0.00"),
    )
    delivered = add_order(
        session,
        number="ORD-DONE",
        status="delivered",
        total=Decimal("200.00"),
        paid=Decimal("200.00"),
        delivery_date=REPORT_DATE + timedelta(days=1),
    )
    add_order(
        session,
        number="ORD-CANCELLED",
        status="cancelled",
        total=Decimal("10.00"),
        paid=Decimal("0.00"),
        delivery_date=REPORT_DATE + timedelta(days=1),
    )
    session.add_all(
        (
            Payment(
                order_id=advance_order.id,
                amount=Decimal("20.00"),
                payment_method="cash",
                payment_status="completed",
                created_at=CREATED_TODAY,
            ),
            Payment(
                order_id=delivered.id,
                amount=Decimal("200.00"),
                payment_method="cash",
                payment_status="completed",
                created_at=CREATED_TODAY,
            ),
            Payment(
                order_id=delivered.id,
                amount=Decimal("5.00"),
                payment_method="cash",
                payment_status="pending",
                created_at=CREATED_TODAY,
            ),
        )
    )
    session.add(
        Approval(
            action_type="price_change",
            requested_by="agent:test",
            requested_by_role="agent",
            approval_status="pending",
            reason="test approval",
        )
    )
    session.add_all(
        (
            TelegramInboundMessage(
                telegram_user_id="1001",
                chat_id="1001",
                message_id="11",
                message_text="synthetic complaint",
                processing_status="processed",
                workflow_intent="complaint",
                workflow_status="awaiting_owner",
            ),
            TelegramInboundMessage(
                telegram_user_id="1002",
                chat_id="1002",
                message_id="12",
                message_text="synthetic owner request",
                processing_status="processed",
                workflow_intent="cancel_order",
                workflow_status="awaiting_owner",
            ),
            TelegramInboundMessage(
                telegram_user_id="1003",
                chat_id="1003",
                message_id="13",
                message_text="synthetic failure",
                processing_status="failed",
                error_category="ProcessingError",
            ),
        )
    )
    session.commit()


def enable_automation(session: Session, owner) -> None:
    update_automation_settings(
        session,
        actor=owner,
        enabled=True,
        reminder_time="09:00",
        summary_time="18:00",
        quiet_start="21:00",
        quiet_end="08:00",
        max_reminders_per_order_per_day=1,
    )


def test_daily_summary_uses_real_records_and_separates_money_metrics(
    db_session: Session, owner
) -> None:
    seed_business_records(db_session)

    report = generate_daily_summary(
        db_session,
        actor=owner,
        report_date=REPORT_DATE,
        now=REPORT_NOW,
    )

    assert report.total_orders_received_today == 4
    assert len(report.tomorrow_scheduled_deliveries) == 1
    assert report.pending_approval_count == 1
    assert report.orders_with_outstanding_payment == 2
    assert report.advance_payments_received_today == Decimal("20.00")
    assert report.completed_orders_today == 1
    assert report.cancelled_orders_today == 1
    assert report.confirmed_order_value == Decimal("300.00")
    assert report.verified_payments_collected_today == Decimal("220.00")
    assert report.outstanding_balance == Decimal("130.00")
    assert report.complaints_requiring_owner_review == 1
    assert report.other_unresolved_requests == 2


def test_manual_summary_preview_is_persisted_without_sending(
    db_session: Session, owner
) -> None:
    seed_business_records(db_session)

    saved = generate_and_save_daily_summary(
        db_session,
        actor=owner,
        report_date=REPORT_DATE,
        now=REPORT_NOW,
    )

    assert saved.delivery_status == "pending"
    assert DailyBusinessSummary.model_validate_json(saved.summary_json).report_date == REPORT_DATE
    audit = db_session.scalar(
        select(AuditLog).where(AuditLog.event_type == "daily_summary_generated")
    )
    assert audit is not None
    assert '"telegram_delivery": "not_attempted"' in audit.details


def test_summary_notification_is_owner_only_and_only_marked_sent_after_confirmation(
    db_session: Session,
    session_factory,
    owner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_business_records(db_session)
    enable_automation(db_session, owner)
    record = generate_and_save_daily_summary(
        db_session, actor=owner, report_date=REPORT_DATE, now=REPORT_NOW
    )
    client = FakeTelegram()

    results = deliver_due_summaries(
        session_factory=session_factory,
        now=REPORT_NOW,
        telegram_client=client,
    )

    db_session.refresh(record)
    assert results[0].delivery_confirmed
    assert record.delivery_status == "sent"
    assert record.sent_at is not None
    assert client.sent[0][0] == "900002"
    assert "Person ORD-" not in client.sent[0][1]
    assert "Verified payments collected today: ₹220.00" in client.sent[0][1]


def test_failed_owner_summary_delivery_uses_safe_bounded_retry(
    db_session: Session,
    session_factory,
    owner,
) -> None:
    enable_automation(db_session, owner)
    record = generate_and_save_daily_summary(
        db_session, actor=owner, report_date=REPORT_DATE, now=REPORT_NOW
    )
    client = FakeTelegram(
        [
            TelegramAPIError(
                "api_key=synthetic-secret-value rate limited",
                retryable=True,
                retry_after_seconds=30,
            )
        ]
    )

    first = deliver_due_summaries(
        session_factory=session_factory,
        now=REPORT_NOW,
        telegram_client=client,
    )
    db_session.refresh(record)
    assert first[0].delivery_status == "retry"
    assert record.delivery_status == "retry"
    assert record.next_retry_at is not None
    assert "synthetic-secret-value" not in record.failure_reason

    second = deliver_due_summaries(
        session_factory=session_factory,
        now=REPORT_NOW + timedelta(minutes=16),
        telegram_client=client,
    )
    db_session.refresh(record)
    assert second[0].delivery_confirmed
    assert record.delivery_status == "sent"
    assert record.delivery_attempt_count == 2


def test_missing_telegram_configuration_preserves_summary_for_dashboard(
    db_session: Session,
    session_factory,
    owner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TELEGRAM_ENABLED", "false")
    enable_automation(db_session, owner)
    record = generate_and_save_daily_summary(
        db_session, actor=owner, report_date=REPORT_DATE, now=REPORT_NOW
    )

    results = deliver_due_summaries(
        session_factory=session_factory,
        now=REPORT_NOW,
    )

    db_session.refresh(record)
    assert results == []
    assert record.delivery_status == "pending"
    assert record.sent_at is None


def test_summary_is_not_delivered_until_owner_enables_automation(
    db_session: Session,
    session_factory,
    owner,
) -> None:
    record = generate_and_save_daily_summary(
        db_session, actor=owner, report_date=REPORT_DATE, now=REPORT_NOW
    )
    client = FakeTelegram()

    results = deliver_due_summaries(
        session_factory=session_factory,
        now=REPORT_NOW,
        telegram_client=client,
    )

    db_session.refresh(record)
    assert results == []
    assert record.delivery_status == "pending"
    assert client.sent == []
