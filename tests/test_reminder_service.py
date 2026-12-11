from collections.abc import Iterator
from datetime import date, datetime, timedelta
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
    AuditLog,
    Approval,
    Customer,
    Order,
    Product,
    Reminder,
    TelegramIdentityLink,
)
from backend.services.authorization_service import (
    agent_principal,
    authenticate_demo_owner,
)
from backend.services.reminder_service import (
    ReminderServiceError,
    is_quiet_hours,
    preview_reminders,
    reminder_counts,
    run_reminder_check,
    simulate_reminder_preview,
    update_automation_settings,
)
from integrations.telegram_bot import TelegramAPIError

BOT_TOKEN = "123456789:" + "A" * 32
BUSINESS_ZONE = ZoneInfo("Asia/Kolkata")


@pytest.fixture
def db_engine(tmp_path) -> Iterator[Engine]:
    engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'reminders.sqlite3').as_posix()}"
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
def owner(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ORDERPILOT_DEMO_OWNER_PIN", "reminder-test-owner")
    monkeypatch.setenv("ORDERPILOT_BUSINESS_TIMEZONE", "Asia/Kolkata")
    monkeypatch.setenv("TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "900001")
    return authenticate_demo_owner("reminder-test-owner")


class FakeTelegram:
    def __init__(self, failures: list[TelegramAPIError] | None = None) -> None:
        self.failures = list(failures or [])
        self.sent: list[tuple[str, str]] = []

    def send_message(self, chat_id: str, text: str) -> int:
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append((chat_id, text))
        return 500 + len(self.sent)


def add_order(
    session: Session,
    *,
    number: str = "ORD-TEST-1",
    status: str = "confirmed",
    payment_status: str = "pending",
    balance: Decimal = Decimal("25.00"),
    paid: Decimal = Decimal("0.00"),
    delivery_date=date(2026, 6, 10),
    delivery_address: str | None = "Verified delivery address",
    language: str = "en",
) -> Order:
    customer = Customer(
        name=f"Customer {number}",
        preferred_language=language,
        phone=f"555-{number[-1]}",
    )
    product = Product(name=f"Product {number}", price=Decimal("25.00"), unit="box")
    session.add_all((customer, product))
    session.flush()
    order = Order(
        order_number=number,
        customer_id=customer.id,
        product_id=product.id,
        quantity=Decimal("1.000"),
        unit="box",
        delivery_date=delivery_date,
        delivery_address=delivery_address,
        unit_price=Decimal("25.00"),
        total_amount=Decimal("25.00"),
        advance_amount=Decimal("0.00"),
        paid_amount=paid,
        balance_amount=balance,
        payment_status=payment_status,
        order_status=status,
    )
    session.add(order)
    session.flush()
    return order


def link_customer(session: Session, order: Order) -> None:
    session.add(
        TelegramIdentityLink(
            telegram_user_id=f"u-{order.customer_id}",
            chat_id=str(70000 + order.customer_id),
            customer_id=order.customer_id,
            link_status="linked",
            verified_by="local-demo-owner",
        )
    )
    session.flush()


def test_unpaid_order_gets_generic_payment_due_reminder_and_audit(
    db_session: Session, owner
) -> None:
    order = add_order(db_session, language="ta")
    link_customer(db_session, order)
    client = FakeTelegram()
    now = datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE)

    result = run_reminder_check(
        db_session, actor=owner, now=now, telegram_client=client
    )

    reminder = db_session.scalar(select(Reminder))
    assert result.created == 1
    assert result.sent == 1
    assert reminder.reminder_type == "payment_due"
    assert reminder.status == "sent"
    assert reminder.delivery_status == "sent"
    assert client.sent[0][0] == str(70000 + order.customer_id)
    assert "நிலுவையில்" in client.sent[0][1]
    audit = db_session.scalar(
        select(AuditLog).where(AuditLog.event_type == "reminder_delivery")
    )
    assert audit is not None
    assert '"delivery_confirmed": true' in audit.details


def test_unverified_customer_stays_pending_and_no_message_is_sent(
    db_session: Session, owner
) -> None:
    add_order(db_session)
    client = FakeTelegram()

    result = run_reminder_check(
        db_session,
        actor=owner,
        now=datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE),
        telegram_client=client,
    )

    reminder = db_session.scalar(select(Reminder))
    assert result.pending == 1
    assert reminder.status == "scheduled"
    assert reminder.delivery_status == "pending"
    assert client.sent == []


def test_scheduler_does_not_send_until_owner_enables_automation(
    db_session: Session, owner
) -> None:
    order = add_order(db_session)
    link_customer(db_session, order)
    client = FakeTelegram()

    result = run_reminder_check(
        db_session,
        actor=None,
        now=datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE),
        telegram_client=client,
    )

    assert not result.enabled
    assert result.created == 0
    assert client.sent == []
    assert db_session.scalar(select(Reminder)) is None


def test_cancelled_orders_are_excluded_and_delivered_orders_skip_delivery_reminders(
    db_session: Session, owner
) -> None:
    tomorrow = datetime(2026, 6, 3, 10, 0, tzinfo=BUSINESS_ZONE).date()
    cancelled = add_order(
        db_session,
        number="ORD-CANCEL",
        status="cancelled",
        delivery_date=tomorrow,
    )
    delivered = add_order(
        db_session,
        number="ORD-DONE",
        status="delivered",
        delivery_date=tomorrow,
    )
    link_customer(db_session, delivered)
    client = FakeTelegram()

    run_reminder_check(
        db_session,
        actor=owner,
        now=datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE),
        telegram_client=client,
    )

    reminders = db_session.scalars(select(Reminder)).all()
    assert all(reminder.order_id != cancelled.id for reminder in reminders)
    assert all(reminder.reminder_type != "delivery_tomorrow" for reminder in reminders)
    assert [item[0] for item in client.sent] == [
        str(70000 + delivered.customer_id)
    ]


def test_payment_reminders_exclude_fully_paid_and_cancelled_orders(
    db_session: Session, owner
) -> None:
    unpaid = add_order(
        db_session,
        number="ORD-UNPAID",
        payment_status="pending",
        balance=Decimal("25.00"),
    )
    partially_paid = add_order(
        db_session,
        number="ORD-PARTIAL",
        payment_status="partially_paid",
        balance=Decimal("10.00"),
        paid=Decimal("15.00"),
    )
    fully_paid = add_order(
        db_session,
        number="ORD-PAID",
        payment_status="paid",
        balance=Decimal("0.00"),
        paid=Decimal("25.00"),
    )
    cancelled = add_order(
        db_session,
        number="ORD-CANCEL-PAYMENT",
        status="cancelled",
        payment_status="pending",
        balance=Decimal("25.00"),
    )
    for order in (unpaid, partially_paid, fully_paid, cancelled):
        link_customer(db_session, order)
    client = FakeTelegram()

    result = run_reminder_check(
        db_session,
        actor=owner,
        now=datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE),
        telegram_client=client,
    )

    reminders = db_session.scalars(select(Reminder)).all()
    reminder_types_by_order = {
        order.id: {
            reminder.reminder_type
            for reminder in reminders
            if reminder.order_id == order.id
        }
        for order in (unpaid, partially_paid, fully_paid, cancelled)
    }
    assert result.created == 2
    assert reminder_types_by_order[unpaid.id] == {"payment_due"}
    assert reminder_types_by_order[partially_paid.id] == {"outstanding_balance"}
    assert reminder_types_by_order[fully_paid.id] == set()
    assert reminder_types_by_order[cancelled.id] == set()
    assert len(client.sent) == 2


def test_tomorrow_delivery_and_owner_attention_go_to_the_owner_or_linked_customer(
    db_session: Session, owner
) -> None:
    tomorrow = datetime(2026, 6, 3, 10, 0, tzinfo=BUSINESS_ZONE).date()
    order = add_order(
        db_session,
        number="ORD-TOMORROW",
        status="confirmed",
        payment_status="paid",
        balance=Decimal("0"),
        paid=Decimal("25.00"),
        delivery_date=tomorrow,
        delivery_address=None,
    )
    link_customer(db_session, order)
    client = FakeTelegram()

    run_reminder_check(
        db_session,
        actor=owner,
        now=datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE),
        telegram_client=client,
    )

    reminders = db_session.scalars(
        select(Reminder).where(Reminder.order_id == order.id)
    ).all()
    assert {item.reminder_type for item in reminders} == {
        "delivery_tomorrow",
        "owner_missing_details",
    }
    assert {chat_id for chat_id, _ in client.sent} == {
        str(70000 + order.customer_id),
        "900001",
    }
    assert all("Customer ORD-TOMORROW" not in text for _, text in client.sent)


def test_pending_approval_and_overdue_delivery_create_owner_alerts(
    db_session: Session, owner
) -> None:
    approved_order = add_order(
        db_session,
        number="ORD-APPROVAL",
        payment_status="paid",
        balance=Decimal("0"),
        paid=Decimal("25.00"),
    )
    overdue_order = add_order(
        db_session,
        number="ORD-OVERDUE",
        status="ready",
        payment_status="paid",
        balance=Decimal("0"),
        paid=Decimal("25.00"),
        delivery_date=date(2026, 6, 1),
    )
    pending_approval = Approval(
        order_id=approved_order.id,
        action_type="order_cancellation",
        requested_by="agent:test",
        requested_by_role="agent",
        approval_status="pending",
    )
    db_session.add(pending_approval)
    db_session.flush()
    client = FakeTelegram()

    run_reminder_check(
        db_session,
        actor=owner,
        now=datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE),
        telegram_client=client,
    )

    reminders = db_session.scalars(select(Reminder)).all()
    assert {reminder.reminder_type for reminder in reminders} == {
        "owner_pending_approval",
        "owner_overdue_delivery",
    }
    assert len(client.sent) == 2
    assert {chat_id for chat_id, _ in client.sent} == {"900001"}
    db_session.refresh(approved_order)
    db_session.refresh(pending_approval)
    assert approved_order.order_status == "confirmed"
    assert pending_approval.approval_status == "pending"


def test_reminder_logs_and_notifications_omit_customer_private_details(
    db_session: Session, owner, caplog: pytest.LogCaptureFixture
) -> None:
    private_name = "PRIVATE_SYNTHETIC_CUSTOMER_NAME"
    private_phone = "PRIVATE_SYNTHETIC_PHONE"
    private_address = "PRIVATE_SYNTHETIC_ADDRESS"
    order = add_order(db_session)
    order.customer.name = private_name
    order.customer.phone = private_phone
    order.delivery_address = private_address
    link_customer(db_session, order)
    client = FakeTelegram()

    run_reminder_check(
        db_session,
        actor=owner,
        now=datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE),
        telegram_client=client,
    )

    assert client.sent
    assert all(
        private_value not in message
        for _, message in client.sent
        for private_value in (private_name, private_phone, private_address)
    )
    assert all(
        private_value not in caplog.text
        for private_value in (private_name, private_phone, private_address)
    )


def test_quiet_hours_defer_messages_without_attempting_delivery(
    db_session: Session, owner
) -> None:
    order = add_order(db_session)
    link_customer(db_session, order)
    client = FakeTelegram()
    now = datetime(2026, 6, 2, 22, 0, tzinfo=BUSINESS_ZONE)

    result = run_reminder_check(
        db_session, actor=owner, now=now, telegram_client=client
    )
    reminder = db_session.scalar(select(Reminder))

    assert is_quiet_hours(now, reminder_settings(db_session, owner))
    assert result.pending == 1
    assert reminder.next_retry_at is not None
    assert client.sent == []


def reminder_settings(session: Session, owner):
    from backend.services.reminder_service import get_automation_settings

    return get_automation_settings(session, actor=owner)


def test_duplicate_run_does_not_create_or_send_duplicate_reminders(
    db_session: Session, owner
) -> None:
    order = add_order(db_session)
    link_customer(db_session, order)
    client = FakeTelegram()
    now = datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE)

    first = run_reminder_check(
        db_session, actor=owner, now=now, telegram_client=client
    )
    second = run_reminder_check(
        db_session, actor=owner, now=now, telegram_client=client
    )

    assert first.sent == 1
    assert second.created == 0
    assert second.sent == 0
    assert len(client.sent) == 1
    assert len(db_session.scalars(select(Reminder)).all()) == 1


def test_only_safe_transient_failure_is_retried_with_bounded_attempts(
    db_session: Session, owner
) -> None:
    order = add_order(db_session)
    link_customer(db_session, order)
    client = FakeTelegram([TelegramAPIError("Rate limited.", retryable=True, retry_after_seconds=30)])
    now = datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE)

    first = run_reminder_check(
        db_session, actor=owner, now=now, telegram_client=client
    )
    reminder = db_session.scalar(select(Reminder))
    assert first.failed == 1
    assert reminder.delivery_status == "retry"
    assert reminder.next_retry_at is not None

    retry_time = now + timedelta(minutes=16)
    second = run_reminder_check(
        db_session, actor=owner, now=retry_time, telegram_client=client
    )
    assert second.sent == 1
    assert reminder.delivery_status == "sent"
    assert reminder.attempt_count == 2
    assert len(client.sent) == 1


def test_permanent_failure_is_not_retried(
    db_session: Session, owner
) -> None:
    order = add_order(db_session)
    link_customer(db_session, order)
    client = FakeTelegram([TelegramAPIError("Forbidden.")])
    now = datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE)

    first = run_reminder_check(
        db_session, actor=owner, now=now, telegram_client=client
    )
    second = run_reminder_check(
        db_session,
        actor=owner,
        now=now + timedelta(days=1),
        telegram_client=client,
    )

    reminder = db_session.scalar(select(Reminder).where(Reminder.order_id == order.id))
    assert first.failed == 1
    assert second.failed == 0
    assert reminder.delivery_status == "failed"
    assert reminder.attempt_count == 1


def test_reminder_failure_details_redact_sensitive_values(
    db_session: Session, owner
) -> None:
    order = add_order(db_session)
    link_customer(db_session, order)
    client = FakeTelegram(
        [TelegramAPIError("api_key=synthetic-secret-value rejected")]
    )

    run_reminder_check(
        db_session,
        actor=owner,
        now=datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE),
        telegram_client=client,
    )

    reminder = db_session.scalar(select(Reminder).where(Reminder.order_id == order.id))
    assert "synthetic-secret-value" not in reminder.failure_reason
    assert "[REDACTED]" in reminder.failure_reason


def test_preview_is_read_only_demo_is_transparent_and_owner_auth_is_enforced(
    db_session: Session, owner
) -> None:
    add_order(db_session)
    before = len(db_session.scalars(select(Reminder)).all())
    previews = preview_reminders(
        db_session,
        actor=owner,
        now=datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE),
    )
    demo = simulate_reminder_preview()

    assert previews
    assert len(db_session.scalars(select(Reminder)).all()) == before
    assert demo.channel == "simulated"
    assert "No database records" in demo.message
    assert "No Telegram message was sent" in demo.message
    with pytest.raises(PermissionError):
        preview_reminders(db_session, actor=agent_principal())


def test_invalid_settings_are_rejected_and_owner_changes_are_audited(
    db_session: Session, owner
) -> None:
    with pytest.raises(ReminderServiceError):
        update_automation_settings(
            db_session,
            actor=owner,
            enabled=True,
            reminder_time="09:00",
            summary_time="18:00",
            quiet_start="08:00",
            quiet_end="08:00",
            max_reminders_per_order_per_day=1,
        )

    update_automation_settings(
        db_session,
        actor=owner,
        enabled=True,
        reminder_time="09:00",
        summary_time="18:00",
        quiet_start="21:00",
        quiet_end="08:00",
        max_reminders_per_order_per_day=2,
    )
    assert reminder_counts(db_session, actor=owner) == {
        "scheduled": 0,
        "sent": 0,
        "failed": 0,
    }
    assert db_session.scalar(
        select(AuditLog).where(AuditLog.event_type == "automation_settings_changed")
    )
