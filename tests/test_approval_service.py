from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from backend.database import (
    Base,
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from backend.models import Approval, AuditLog, Customer, Order, Payment, Product
from backend.schemas import OrderCreate, ProductCreate
from backend.services.approval_service import (
    ApprovalAlreadyProcessedError,
    ApprovalExpiredError,
    InvalidApprovalRequestError,
    approve_approval,
    create_approval_request,
    get_approval_history,
    get_pending_approvals,
    reject_approval,
)
from backend.services.authorization_service import (
    ActionCategory,
    ActorPrincipal,
    AuthorizationError,
    agent_principal,
    authenticate_demo_owner,
)
from backend.services.order_service import create_order
from backend.services.product_service import create_product


@pytest.fixture
def test_engine(tmp_path) -> Iterator[Engine]:
    engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'approval_test.sqlite3').as_posix()}"
    )
    initialize_database(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def approval_session(test_engine: Engine) -> Iterator[Session]:
    session = create_session_factory(test_engine)()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch) -> ActorPrincipal:
    monkeypatch.setenv("ORDERPILOT_DEMO_OWNER_PIN", "approval-test-owner-pin")
    return authenticate_demo_owner("approval-test-owner-pin")


def add_records(
    session: Session,
    *,
    price: Decimal = Decimal("12500.00"),
) -> tuple[Customer, Product]:
    customer = Customer(
        name="Approval Test Customer",
        address="20 Approval Street",
    )
    product = Product(
        name="Approval Test Product",
        price=price,
        unit="box",
        is_active=True,
    )
    session.add_all((customer, product))
    session.flush()
    return customer, product


def create_high_value_request(
    session: Session,
    customer: Customer,
    product: Product,
    *,
    requested_by: ActorPrincipal | None = None,
    expires_in: timedelta = timedelta(hours=24),
    idempotency_key: str | None = None,
) -> Approval:
    order_data = OrderCreate(
        customer_id=customer.id,
        product_id=product.id,
        quantity=Decimal("1"),
        delivery_address=customer.address,
    )
    total = order_data.quantity * product.price
    return create_approval_request(
        session,
        action_type=ActionCategory.HIGH_VALUE_ORDER_CREATION,
        requested_by=requested_by or agent_principal("agent:test"),
        request_details={
            "order": order_data.model_dump(mode="json", exclude={"advance_amount"}),
            "expected_product_price": product.price,
            "expected_total_amount": total,
        },
        reason="High-value order requires approval.",
        entity_type="order",
        idempotency_key=idempotency_key,
        expires_in=expires_in,
    )


def test_owner_approves_and_executes_valid_high_value_order(
    approval_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = add_records(approval_session)
    approval = create_high_value_request(approval_session, customer, product)

    decision = approve_approval(
        approval_session,
        approval.id,
        actor=owner,
        decision_reason="Catalog and delivery details verified.",
    )

    approval_session.refresh(approval)
    order = approval_session.get(Order, approval.order_id)
    assert decision.success is True
    assert decision.execution_result == "executed"
    assert approval.approval_status == "approved"
    assert approval.approved_by == owner.actor_id
    assert approval.processed_at is not None
    assert order is not None
    assert order.total_amount == Decimal("12500.00")
    assert order.order_status == "new"


def test_owner_can_reject_without_executing_request(
    approval_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = add_records(approval_session)
    approval = create_high_value_request(approval_session, customer, product)

    rejected = reject_approval(
        approval_session,
        approval.id,
        actor=owner,
        rejection_reason="The customer details need clarification.",
    )

    assert rejected.approval_status == "rejected"
    assert rejected.decided_by == owner.actor_id
    assert rejected.rejection_reason
    assert approval_session.scalar(select(Order.id)) is None


def test_agent_cannot_approve_restricted_action(
    approval_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = add_records(approval_session)
    approval = create_high_value_request(approval_session, customer, product)

    with pytest.raises(AuthorizationError):
        approve_approval(
            approval_session,
            approval.id,
            actor=agent_principal("agent:unauthorized"),
            decision_reason="Attempted approval.",
        )
    approval_session.refresh(approval)
    assert approval.approval_status == "pending"


def test_duplicate_approval_request_returns_existing_pending_request(
    approval_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = add_records(approval_session)
    first = create_high_value_request(
        approval_session,
        customer,
        product,
        idempotency_key="same-source-request",
    )
    second = create_high_value_request(
        approval_session,
        customer,
        product,
        idempotency_key="same-source-request",
    )

    assert second.id == first.id
    assert len(get_pending_approvals(
        approval_session,
        actor=owner,
    )) == 1


def test_processed_approval_cannot_be_replayed(
    approval_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = add_records(approval_session)
    approval = create_high_value_request(approval_session, customer, product)
    approve_approval(
        approval_session,
        approval.id,
        actor=owner,
        decision_reason="Approved after review.",
    )

    with pytest.raises(ApprovalAlreadyProcessedError):
        approve_approval(
            approval_session,
            approval.id,
            actor=owner,
            decision_reason="Replay attempt.",
        )
    assert approval_session.scalar(select(Order.id)) is not None
    assert approval_session.scalar(select(Order.id).where(Order.id != approval.order_id)) is None


def test_stale_product_price_cancels_request_without_creating_order(
    approval_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = add_records(approval_session)
    approval = create_high_value_request(approval_session, customer, product)
    product.price = Decimal("13000.00")
    approval_session.commit()

    decision = approve_approval(
        approval_session,
        approval.id,
        actor=owner,
        decision_reason="Reviewed the request.",
    )

    assert decision.success is False
    assert decision.execution_result == "failed"
    assert approval.approval_status == "cancelled"
    assert approval.execution_result == "failed"
    assert approval_session.scalar(select(Order.id)) is None


def test_payment_requires_owner_evidence_and_creates_one_payment(
    approval_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = add_records(
        approval_session,
        price=Decimal("100.00"),
    )
    order = create_order(
        approval_session,
        OrderCreate(
            customer_id=customer.id,
            product_id=product.id,
            quantity=Decimal("1"),
        ),
        actor=agent_principal("agent:payment-test"),
    )
    request = create_approval_request(
        approval_session,
        action_type=ActionCategory.PAYMENT_CONFIRMATION,
        requested_by=agent_principal("agent:payment-ui"),
        request_details={
            "order_id": order.id,
            "amount": Decimal("25.00"),
            "payment_method": "cash",
        },
        reason="Payment requires manual owner verification.",
        entity_type="order",
        entity_id=order.id,
        order_id=order.id,
    )

    with pytest.raises(InvalidApprovalRequestError, match="Manually verify"):
        approve_approval(
            approval_session,
            request.id,
            actor=owner,
            decision_reason="No evidence was checked.",
        )
    assert request.approval_status == "pending"
    assert approval_session.query(Payment).count() == 0

    decision = approve_approval(
        approval_session,
        request.id,
        actor=owner,
        decision_reason="Cash receipt checked against the business record.",
        payment_evidence_verified=True,
    )
    assert decision.success is True
    assert approval_session.query(Payment).count() == 1
    approval_session.refresh(order)
    assert order.paid_amount == Decimal("25.00")


def test_cancellation_requires_owner_approval(
    approval_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = add_records(
        approval_session,
        price=Decimal("10.00"),
    )
    order = create_order(
        approval_session,
        OrderCreate(
            customer_id=customer.id,
            product_id=product.id,
            quantity=Decimal("1"),
        ),
        actor=agent_principal("agent:cancellation-test"),
    )
    request = create_approval_request(
        approval_session,
        action_type=ActionCategory.ORDER_CANCELLATION,
        requested_by=agent_principal("agent:orders-ui"),
        request_details={
            "order_id": order.id,
            "customer_id": customer.id,
            "reason": "Customer requested cancellation.",
        },
        reason="Cancellation requires owner review.",
        entity_type="order",
        entity_id=order.id,
        order_id=order.id,
    )
    assert order.order_status == "new"

    decision = approve_approval(
        approval_session,
        request.id,
        actor=owner,
        decision_reason="Verified cancellation request.",
    )

    approval_session.refresh(order)
    assert decision.success is True
    assert order.order_status == "cancelled"


def test_product_price_change_executes_only_after_owner_approval(
    approval_session: Session,
    owner: ActorPrincipal,
) -> None:
    product = create_product(
        approval_session,
        ProductCreate(name="Price Review Product", price="10.00", unit="box"),
        actor=owner,
    )
    request = create_approval_request(
        approval_session,
        action_type=ActionCategory.PRICE_MODIFICATION,
        requested_by=agent_principal("agent:products-ui"),
        request_details={
            "operation": "update_product",
            "product_id": product.id,
            "original_price": product.price,
            "product": {
                "name": product.name,
                "description": product.description,
                "price": "12.00",
                "unit": product.unit,
                "is_active": product.is_active,
            },
        },
        reason="Product price change requires review.",
        entity_type="product",
        entity_id=product.id,
    )

    decision = approve_approval(
        approval_session,
        request.id,
        actor=owner,
        decision_reason="The updated price is approved.",
    )

    approval_session.refresh(product)
    assert decision.success is True
    assert product.price == Decimal("12.00")


def test_rejection_records_approver_and_audit_event(
    approval_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = add_records(approval_session)
    approval = create_high_value_request(approval_session, customer, product)
    rejected = reject_approval(
        approval_session,
        approval.id,
        actor=owner,
        rejection_reason="Not approved for this delivery date.",
    )

    audit = approval_session.scalar(
        select(AuditLog).where(AuditLog.event_type == "approval_rejected")
    )
    assert rejected.decided_by == owner.actor_id
    assert audit is not None
    assert audit.approver_id == owner.actor_id
    assert audit.result == "rejected"


def test_expired_request_is_closed_and_cannot_execute(
    approval_session: Session,
    owner: ActorPrincipal,
) -> None:
    customer, product = add_records(approval_session)
    approval = create_high_value_request(approval_session, customer, product)
    approval.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    approval_session.commit()

    with pytest.raises(ApprovalExpiredError):
        approve_approval(
            approval_session,
            approval.id,
            actor=owner,
            decision_reason="Late approval.",
        )
    approval_session.refresh(approval)
    assert approval.approval_status == "cancelled"
    assert approval.execution_result == "expired"
    assert approval_session.scalar(select(Order.id)) is None


def test_pending_and_history_queries_are_owner_only(
    approval_session: Session,
) -> None:
    customer, product = add_records(approval_session)
    create_high_value_request(approval_session, customer, product)

    with pytest.raises(AuthorizationError):
        get_pending_approvals(
            approval_session,
            actor=agent_principal("agent:reader"),
        )
    with pytest.raises(AuthorizationError):
        get_approval_history(
            approval_session,
            actor=agent_principal("agent:reader"),
        )


def test_legacy_approval_and_audit_records_survive_schema_migration(
    tmp_path,
) -> None:
    engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'legacy_approvals.sqlite3').as_posix()}"
    )
    try:
        Base.metadata.create_all(
            bind=engine,
            tables=[
                Customer.__table__,
                Product.__table__,
                Order.__table__,
                Payment.__table__,
            ],
        )
        with create_session_factory(engine)() as session:
            customer = Customer(name="Legacy Approval Customer")
            product = Product(name="Legacy Approval Product", price=Decimal("1"))
            session.add_all((customer, product))
            session.flush()
            order = Order(
                order_number="ORD-LEGACY-001",
                customer_id=customer.id,
                product_id=product.id,
                quantity=Decimal("1"),
                unit="unit",
                unit_price=Decimal("1"),
                total_amount=Decimal("1"),
                advance_amount=Decimal("0"),
                paid_amount=Decimal("0"),
                balance_amount=Decimal("1"),
                payment_status="pending",
                order_status="new",
            )
            session.add(order)
            session.commit()

        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    CREATE TABLE approvals (
                        id INTEGER PRIMARY KEY,
                        order_id INTEGER NOT NULL REFERENCES orders(id),
                        action_type VARCHAR(64) NOT NULL,
                        requested_by VARCHAR(128) NOT NULL,
                        approval_status VARCHAR(16) NOT NULL
                            CHECK (approval_status IN ('pending', 'approved', 'rejected', 'cancelled')),
                        approved_by VARCHAR(128),
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO approvals
                    (id, order_id, action_type, requested_by, approval_status,
                     approved_by, created_at, updated_at)
                    VALUES (77, 1, 'legacy_action', 'legacy-agent', 'approved',
                            'legacy-owner', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE audit_logs (
                        id INTEGER PRIMARY KEY,
                        event_type VARCHAR(64) NOT NULL,
                        entity_type VARCHAR(64) NOT NULL,
                        entity_id VARCHAR(64) NOT NULL,
                        action VARCHAR(64) NOT NULL,
                        result VARCHAR(32) NOT NULL,
                        details TEXT,
                        created_at DATETIME NOT NULL
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO audit_logs
                    (id, event_type, entity_type, entity_id, action, result,
                     details, created_at)
                    VALUES (88, 'legacy_event', 'order', 'ORD-LEGACY-001',
                            'legacy_action', 'success', '{}', CURRENT_TIMESTAMP)
                    """
                )
            )

        initialize_database(engine)
        with create_session_factory(engine)() as session:
            migrated_approval = session.get(Approval, 77)
            migrated_audit = session.get(AuditLog, 88)
            assert migrated_approval is not None
            assert migrated_approval.approval_status == "approved"
            assert migrated_approval.approved_by == "legacy-owner"
            assert migrated_approval.order_id == 1
            assert migrated_audit is not None
            assert migrated_audit.event_type == "legacy_event"
            assert migrated_audit.actor_id is None
    finally:
        engine.dispose()
