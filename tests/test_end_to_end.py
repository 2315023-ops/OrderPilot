"""Cross-service workflows using isolated SQLite and mocked external APIs."""

from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from agent.orchestrator import orchestrate_message
from agent.schemas import AgentContext
from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from backend.models import (
    Approval,
    AuditLog,
    Customer,
    GoogleSheetsSync,
    Order,
    Payment,
    Product,
    Reminder,
    TelegramIdentityLink,
)
from backend.schemas import CustomerCreate, OrderCreate, ProductCreate
from backend.services.customer_service import create_customer
from backend.services.product_service import create_product
from backend.services.approval_service import (
    InvalidApprovalRequestError,
    approve_approval,
    create_approval_request,
)
from backend.services.authorization_service import (
    ActionCategory,
    ActorPrincipal,
    ActorRole,
    agent_principal,
    authenticate_demo_owner,
)
from backend.services.order_service import create_order, record_payment
from backend.services.reminder_service import run_reminder_check, update_automation_settings
from backend.services.summary_service import generate_daily_summary
from backend.services.sync_service import sync_order
from integrations.google_sheets import GoogleSheetsAPIError
from integrations.telegram_bot import (
    TelegramAPIError,
    TelegramConfig,
    process_telegram_update,
)

BUSINESS_ZONE = ZoneInfo("Asia/Kolkata")
FIXED_NOW = datetime(2026, 6, 2, 10, 0, tzinfo=BUSINESS_ZONE)


@pytest.fixture
def workflow_engine() -> Iterator[Engine]:
    engine = create_database_engine("sqlite:///:memory:")
    initialize_database(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def workflow_session(workflow_engine: Engine) -> Iterator[Session]:
    session = create_session_factory(workflow_engine)()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch) -> ActorPrincipal:
    monkeypatch.setenv("ORDERPILOT_DEMO_OWNER_PIN", "e2e-test-owner-pin")
    monkeypatch.setenv("ORDERPILOT_BUSINESS_TIMEZONE", "Asia/Kolkata")
    return authenticate_demo_owner("e2e-test-owner-pin")


def _business_records(
    session: Session,
    *,
    customer_name: str = "Synthetic Test Customer",
    product_name: str = "Chocolate Cake",
    unit: str = "kg",
    price: Decimal = Decimal("18.25"),
    address: str = "12 Main Street",
) -> tuple[Customer, Product]:
    customer = Customer(
        name=customer_name,
        address=address,
        preferred_language="English",
    )
    product = Product(
        name=product_name,
        price=price,
        unit=unit,
        is_active=True,
    )
    session.add_all((customer, product))
    session.flush()
    return customer, product


def _create_order(
    session: Session,
    customer: Customer,
    product: Product,
    *,
    status: str = "new",
    delivery_date: date | None = None,
) -> Order:
    order = create_order(
        session,
        OrderCreate(
            customer_id=customer.id,
            product_id=product.id,
            quantity=Decimal("2"),
            delivery_date=delivery_date,
            delivery_address=customer.address,
        ),
        actor=agent_principal("agent:end-to-end-test"),
    )
    order.order_status = status
    session.commit()
    return order


def test_customer_product_order_persists_across_session_reload(
    workflow_engine: Engine,
    owner: ActorPrincipal,
) -> None:
    session_factory = create_session_factory(workflow_engine)
    with session_factory() as session:
        customer = create_customer(
            session,
            CustomerCreate(
                name="E2E Synthetic Customer",
                phone="555-0101",
                address="12 Synthetic Main Street",
                preferred_language="English",
            ),
            actor=owner,
        )
        product = create_product(
            session,
            ProductCreate(
                name="E2E Synthetic Product",
                description="Synthetic workflow test item",
                price=Decimal("17.50"),
                unit="box",
            ),
            actor=owner,
        )
        order = create_order(
            session,
            OrderCreate(
                customer_id=customer.id,
                product_id=product.id,
                quantity=Decimal("3.000"),
                delivery_date=date(2026, 6, 3),
            ),
            actor=agent_principal("agent:e2e-persistence-test"),
        )
        order_number = order.order_number

        assert order.unit_price == Decimal("17.50")
        assert order.total_amount == Decimal("52.50")
        assert order.balance_amount == Decimal("52.50")

    with session_factory() as reloaded_session:
        persisted_order = reloaded_session.scalar(
            select(Order).where(Order.order_number == order_number)
        )
        assert persisted_order is not None
        assert persisted_order.customer.name == "E2E Synthetic Customer"
        assert persisted_order.product.name == "E2E Synthetic Product"
        assert persisted_order.quantity == Decimal("3.000")
        assert persisted_order.unit == "box"
        assert persisted_order.unit_price == Decimal("17.50")
        assert persisted_order.total_amount == Decimal("52.50")
        assert persisted_order.delivery_address == "12 Synthetic Main Street"
        assert reloaded_session.scalar(
            select(AuditLog).where(
                AuditLog.event_type == "order_created",
                AuditLog.entity_id == order_number,
            )
        ) is not None


def test_complete_high_value_order_waits_for_owner_then_audits_creation(
    workflow_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = _business_records(
        workflow_session, price=Decimal("7000.00")
    )

    workflow = orchestrate_message(
        workflow_session,
        "Please deliver 2 kg chocolate cake tomorrow at 5 pm to 12 Main Street",
        context=AgentContext(
            channel="streamlit",
            verified_customer_id=customer.id,
            request_id="e2e:high-value-order-1",
        ),
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )

    assert workflow.detected_language == "English"
    assert workflow.intent == "new_order"
    assert workflow.extracted_data["product_name"] == product.name.lower()
    assert workflow.extracted_data["quantity"] == Decimal("2")
    assert workflow.extracted_data["delivery_address"] == "12 Main Street"
    assert workflow.extracted_data["order_draft"]["unit_price"] == Decimal("7000.00")
    assert workflow.extracted_data["order_draft"]["total_amount"] == Decimal("14000.00")
    assert workflow.approval_required is True
    assert workflow.execution_status == "awaiting_owner"
    assert workflow_session.scalar(select(Order.id)) is None

    approval = workflow_session.get(Approval, workflow.approval_id)
    assert approval is not None and approval.approval_status == "pending"
    decision = approve_approval(
        workflow_session,
        approval.id,
        actor=owner,
        decision_reason="Verified customer, product availability, and catalog price.",
    )

    created_order = workflow_session.scalar(
        select(Order).where(Order.customer_id == customer.id)
    )
    assert decision.success is True
    assert created_order is not None
    assert created_order.product_id == product.id
    assert created_order.total_amount == Decimal("14000.00")
    assert created_order.order_status == "new"
    assert len(
        workflow_session.scalars(
            select(Order.id).where(Order.customer_id == customer.id)
        ).all()
    ) == 1
    assert workflow_session.scalar(
        select(AuditLog).where(
            AuditLog.event_type == "order_created",
            AuditLog.entity_id == created_order.order_number,
        )
    ) is not None


def test_incomplete_order_generates_clarification_without_order(
    workflow_session: Session,
) -> None:
    customer, _ = _business_records(workflow_session)

    workflow = orchestrate_message(
        workflow_session,
        "I need 2 kg chocolate cake",
        context={"channel": "streamlit", "verified_customer_id": customer.id},
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )

    assert workflow.intent == "new_order"
    assert workflow.execution_status == "awaiting_details"
    assert {"delivery_date"} <= set(workflow.missing_fields)
    assert workflow.customer_response
    assert workflow.order_id is None
    assert workflow_session.scalar(select(Order.id)) is None


@pytest.mark.parametrize(
    ("message", "expected_missing_field"),
    [
        ("I need 2 kg tomorrow.", "product_name"),
        (
            "I need chocolate cake tomorrow and deliver to 12 Main Street.",
            "quantity",
        ),
    ],
)
def test_missing_product_or_quantity_is_clarified_without_order(
    workflow_session: Session,
    message: str,
    expected_missing_field: str,
) -> None:
    customer, _ = _business_records(workflow_session)

    workflow = orchestrate_message(
        workflow_session,
        message,
        context={
            "channel": "streamlit",
            "verified_customer_id": customer.id,
        },
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )

    assert workflow.intent == "new_order"
    assert workflow.execution_status == "awaiting_details"
    assert expected_missing_field in workflow.missing_fields
    assert workflow.customer_response
    assert workflow.order_id is None
    assert workflow_session.scalar(select(Order.id)) is None


def test_unknown_product_is_held_for_owner_verification_without_order(
    workflow_session: Session,
) -> None:
    customer, _ = _business_records(workflow_session)

    workflow = orchestrate_message(
        workflow_session,
        "Please deliver 2 kg dragon fruit tomorrow to 12 Main Street.",
        context={
            "channel": "streamlit",
            "verified_customer_id": customer.id,
        },
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )

    assert workflow.intent == "new_order"
    assert workflow.execution_status == "awaiting_owner"
    assert workflow.next_action == "verify_requested_product"
    assert "product_name" in workflow.missing_fields
    assert workflow.order_id is None
    assert workflow_session.scalar(select(Order.id)) is None


@pytest.mark.parametrize(
    ("language", "product_name", "unit", "message", "expected_language", "clarifies"),
    [
        (
            "Tamil",
            "சாக்லேட் கேக்",
            "kg",
            "எனக்கு 1 கிலோ சாக்லேட் கேக் வேண்டும் நாளை மாலை 5 மணிக்கு. முகவரி: 12 Main Street.",
            "Tamil",
            False,
        ),
        (
            "Tanglish",
            "Samosa",
            "piece",
            "Anna enakku 3 piece samosa venum naalaiku 12 mani ku deliver to 8 Temple Road",
            "Tanglish",
            True,
        ),
    ],
)
def test_tamil_and_tanglish_workflows_detect_language_and_clarify(
    workflow_session: Session,
    language: str,
    product_name: str,
    unit: str,
    message: str,
    expected_language: str,
    clarifies: bool,
) -> None:
    customer, product = _business_records(
        workflow_session,
        customer_name=f"Synthetic {language} customer",
        product_name=product_name,
        unit=unit,
        price=Decimal("10.00"),
    )

    workflow = orchestrate_message(
        workflow_session,
        message,
        context={"channel": "streamlit", "verified_customer_id": customer.id},
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )

    assert workflow.detected_language == expected_language
    assert workflow.intent == "new_order"
    assert workflow.extracted_data["product_name"] == product_name.lower()
    assert workflow.extracted_data["quantity"] is not None
    if clarifies:
        assert workflow.execution_status == "awaiting_details"
        assert workflow.extracted_data["ambiguous_fields"] == ["delivery_time"]
        assert workflow.customer_response
        assert workflow.order_id is None
        assert workflow_session.scalar(select(Order.id)) is None
    else:
        assert workflow.execution_status == "completed"
        assert workflow.order_id is not None
        assert workflow_session.get(Order, workflow.order_id).product_id == product.id


def test_cancellation_requires_approval_and_remains_unchanged_until_approved(
    workflow_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = _business_records(workflow_session, price=Decimal("10.00"))
    order = _create_order(workflow_session, customer, product)

    workflow = orchestrate_message(
        workflow_session,
        "Please cancel my order",
        context={
            "channel": "streamlit",
            "verified_customer_id": customer.id,
            "verified_order_number": order.order_number,
            "request_id": "e2e:cancel-1",
        },
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )

    assert workflow.approval_required is True
    assert workflow.execution_status == "awaiting_owner"
    assert order.order_status == "new"
    assert workflow_session.scalar(
        select(AuditLog).where(
            AuditLog.event_type == "approval_requested",
            AuditLog.entity_id == str(workflow.approval_id),
        )
    ) is not None
    decision = approve_approval(
        workflow_session,
        workflow.approval_id,
        actor=owner,
        decision_reason="Confirmed the customer request.",
    )
    workflow_session.refresh(order)

    assert decision.success is True
    assert order.order_status == "cancelled"
    assert workflow_session.scalar(
        select(AuditLog).where(AuditLog.event_type == "order_cancelled")
    ) is not None


def test_unverified_payment_enquiry_does_not_change_payment_state(
    workflow_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = _business_records(workflow_session, price=Decimal("50.00"))
    order = _create_order(workflow_session, customer, product)

    workflow = orchestrate_message(
        workflow_session,
        "I paid 25 for my order",
        context={
            "channel": "streamlit",
            "verified_customer_id": customer.id,
            "verified_order_number": order.order_number,
        },
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )
    assert workflow.intent == "payment_enquiry"
    assert workflow.execution_status == "awaiting_owner"
    assert order.paid_amount == Decimal("0.00")
    assert workflow_session.scalar(select(Payment.id)) is None

    approval = create_approval_request(
        workflow_session,
        action_type=ActionCategory.PAYMENT_CONFIRMATION,
        requested_by=agent_principal("agent:e2e-payment"),
        request_details={
            "order_id": order.id,
            "amount": Decimal("25.00"),
            "payment_method": "cash",
        },
        reason="Owner must verify payment evidence.",
        entity_type="order",
        entity_id=order.id,
        order_id=order.id,
    )
    with pytest.raises(InvalidApprovalRequestError, match="Manually verify"):
        approve_approval(
            workflow_session,
            approval.id,
            actor=owner,
            decision_reason="Evidence not checked.",
        )
    assert approval.approval_status == "pending"
    assert workflow_session.scalar(select(Payment.id)) is None

    decision = approve_approval(
        workflow_session,
        approval.id,
        actor=owner,
        decision_reason="Verified against the business receipt.",
        payment_evidence_verified=True,
    )
    workflow_session.refresh(order)
    assert decision.success is True
    assert order.paid_amount == Decimal("25.00")
    assert order.payment_status == "partially_paid"


class _FakeTelegram:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[tuple[str, str]] = []

    def send_message(self, chat_id: str, text: str) -> int:
        if self.fail:
            raise TelegramAPIError("Mock Telegram delivery failure.")
        self.sent.append((chat_id, text))
        return 700 + len(self.sent)


def _telegram_update(
    *, update_id: int = 1001, user_id: int = 7001, message_id: int = 55
) -> dict[str, object]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "text": "Where is my order?",
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id},
        },
    }


def test_telegram_ingress_is_deduplicated_and_failure_is_not_reported_sent(
    workflow_engine: Engine,
    workflow_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORDERPILOT_DEMO_MODE", "true")
    factory = create_session_factory(workflow_engine)
    with factory() as session:
        customer = Customer(name="Telegram synthetic customer")
        session.add(customer)
        session.flush()
        session.add(
            TelegramIdentityLink(
                telegram_user_id="7001",
                chat_id="7001",
                customer_id=customer.id,
                link_status="linked",
                verified_by="test-owner",
            )
        )
        session.commit()
    config = TelegramConfig(
        bot_token="123456789:" + "A" * 32,
        owner_chat_id="900001",
        enabled=True,
    )
    client = _FakeTelegram()
    update = _telegram_update()
    first = process_telegram_update(
        update,
        config=config,
        session_factory=factory,
        api_client=client,
    )
    duplicate = process_telegram_update(
        update,
        config=config,
        session_factory=factory,
        api_client=client,
    )
    assert first.status == "processed"
    assert first.delivery_status == "sent"
    assert duplicate.status == "duplicate"
    assert len(client.sent) == 1

    failed = process_telegram_update(
        _telegram_update(update_id=1002, message_id=56),
        config=config,
        session_factory=factory,
        api_client=_FakeTelegram(fail=True),
    )
    assert failed.status == "processed"
    assert failed.delivery_status == "failed"
    with factory() as session:
        linked_identity = session.scalar(
            select(TelegramIdentityLink).where(
                TelegramIdentityLink.telegram_user_id == "7001"
            )
        )
        assert linked_identity is not None
        assert linked_identity.customer_id == customer.id
        assert linked_identity.link_status == "linked"


class _FailingSheets:
    def upsert_order(self, _order: Order) -> None:
        raise GoogleSheetsAPIError(
            "Mock Sheets write failure.", category="network_error", retryable=True
        )


def test_google_sheets_failure_keeps_sqlite_order_and_sync_pending(
    workflow_session: Session,
    owner: ActorPrincipal,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    customer, product = _business_records(workflow_session)
    order = _create_order(workflow_session, customer, product)
    credential_file = tmp_path / "fake-service-account.json"
    credential_file.write_text("test-only", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_SHEETS_ENABLED", "true")
    monkeypatch.setenv("GOOGLE_SHEETS_SPREADSHEET_ID", "test-sheet")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_FILE", str(credential_file))

    result = sync_order(
        workflow_session,
        order.id,
        actor=owner,
        client=_FailingSheets(),
    )

    workflow_session.refresh(order)
    sync = workflow_session.scalar(
        select(GoogleSheetsSync).where(GoogleSheetsSync.order_id == order.id)
    )
    assert result.success is False
    assert result.status == "failed"
    assert workflow_session.get(Order, order.id) is order
    assert order.order_number == result.order_number
    assert sync is not None and sync.sync_status == "failed"


def test_reminders_are_deduplicated_and_summary_uses_persisted_records(
    workflow_session: Session,
    owner: ActorPrincipal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:" + "A" * 32)
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "900001")
    customer, product = _business_records(workflow_session)
    order = _create_order(
        workflow_session,
        customer,
        product,
        delivery_date=date(2026, 6, 3),
    )
    order.order_status = "confirmed"
    order.created_at = FIXED_NOW.replace(tzinfo=None)
    workflow_session.commit()
    workflow_session.add(
        TelegramIdentityLink(
            telegram_user_id="user-e2e",
            chat_id="7002",
            customer_id=customer.id,
            link_status="linked",
            verified_by=owner.actor_id,
        )
    )
    update_automation_settings(
        workflow_session,
        actor=owner,
        enabled=True,
        reminder_time="09:00",
        summary_time="18:00",
        quiet_start="21:00",
        quiet_end="08:00",
        max_reminders_per_order_per_day=1,
    )
    client = _FakeTelegram()
    first_run = run_reminder_check(
        workflow_session,
        actor=owner,
        now=FIXED_NOW,
        telegram_client=client,
    )
    second_run = run_reminder_check(
        workflow_session,
        actor=owner,
        now=FIXED_NOW,
        telegram_client=client,
    )

    report = generate_daily_summary(
        workflow_session,
        actor=owner,
        report_date=date(2026, 6, 2),
        now=FIXED_NOW,
    )
    assert first_run.created >= 1
    assert second_run.created == 0
    assert len(client.sent) == 1
    assert workflow_session.scalar(select(Reminder)) is not None
    assert report.total_orders_received_today == 1
    assert report.confirmed_order_value == Decimal("36.50")
    assert report.verified_payments_collected_today == Decimal("0.00")
    assert report.outstanding_balance == Decimal("36.50")
