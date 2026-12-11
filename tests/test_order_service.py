from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from backend.models import AuditLog, Customer, Order, Payment, Product
from backend.schemas import OrderCreate, OrderUpdate
from backend.services.authorization_service import (
    AuthorizationError,
    agent_principal,
    authenticate_demo_owner,
    customer_principal,
)
from backend.services.order_service import (
    InvalidOrderTransitionError,
    OrderValidationError,
    PossibleDuplicateOrderError,
    cancel_order,
    create_order,
    filter_orders,
    find_possible_duplicate_orders,
    get_all_orders,
    get_order_by_id,
    get_order_by_number,
    get_order_summary,
    get_orders_for_customer,
    record_payment,
    search_orders,
    update_order,
    update_order_status,
)

TEST_AGENT = agent_principal("agent:order-service-tests")


@pytest.fixture
def test_engine(tmp_path) -> Iterator[Engine]:
    database_file = tmp_path / "order_service_test.sqlite3"
    test_engine = create_database_engine(f"sqlite:///{database_file.as_posix()}")
    initialize_database(test_engine)
    try:
        yield test_engine
    finally:
        test_engine.dispose()


@pytest.fixture
def db_session(test_engine: Engine) -> Iterator[Session]:
    session = create_session_factory(test_engine)()
    try:
        yield session
    finally:
        session.close()


def add_customer(session: Session, name: str = "Morgan Lee") -> Customer:
    customer = Customer(name=name, phone=f"555-{len(name):04d}")
    session.add(customer)
    session.flush()
    return customer


def add_product(
    session: Session, *, price: Decimal = Decimal("12.50"), active: bool = True
) -> Product:
    product = Product(
        name=f"Product {price}", price=price, unit="box", is_active=active
    )
    session.add(product)
    session.flush()
    return product


def owner_actor(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ORDERPILOT_DEMO_OWNER_PIN", "unit-test-owner-pin")
    return authenticate_demo_owner("unit-test-owner-pin")


def make_order_data(
    customer: Customer,
    product: Product,
    *,
    quantity: Decimal = Decimal("2.000"),
    delivery_date: date | None = None,
    advance_amount: Decimal = Decimal("0.00"),
) -> OrderCreate:
    return OrderCreate(
        customer_id=customer.id,
        product_id=product.id,
        quantity=quantity,
        delivery_date=delivery_date,
        advance_amount=advance_amount,
    )


def test_order_creation_generates_number_and_calculates_total(
    db_session: Session,
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)

    order = create_order(
        db_session,
        make_order_data(customer, product, quantity=Decimal("2.5")),
        actor=TEST_AGENT,
    )

    assert order.order_number.startswith(f"ORD-{date.today().year}-")
    assert order.customer.name == "Morgan Lee"
    assert order.product.id == product.id
    assert order.total_amount == Decimal("31.25")
    assert order.paid_amount == Decimal("0.00")
    assert order.balance_amount == Decimal("31.25")
    assert order.payment_status == "pending"
    assert get_order_by_number(
        db_session, order.order_number, actor=TEST_AGENT
    ).id == order.id


def test_missing_customer_is_rejected(db_session: Session) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)

    with pytest.raises(OrderValidationError, match="customer does not exist"):
        create_order(
            db_session,
            {
                "customer_id": customer.id + 100,
                "product_id": product.id,
                "quantity": "1",
            },
            actor=TEST_AGENT,
        )


def test_missing_product_is_rejected(db_session: Session) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)

    with pytest.raises(OrderValidationError, match="product does not exist"):
        create_order(
            db_session,
            {
                "customer_id": customer.id,
                "product_id": product.id + 100,
                "quantity": "1",
            },
            actor=TEST_AGENT,
        )


def test_verified_advance_creates_payment_and_calculates_balance(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    order = create_order(
        db_session,
        make_order_data(
            customer,
            product,
            advance_amount=Decimal("5.00"),
        ),
        actor=owner_actor(monkeypatch),
        verified_advance=True,
        payment_method="cash",
    )

    assert order.total_amount == Decimal("25.00")
    assert order.advance_amount == Decimal("5.00")
    assert order.paid_amount == Decimal("5.00")
    assert order.balance_amount == Decimal("20.00")
    assert order.payment_status == "partially_paid"
    assert len(order.payments) == 1
    assert order.payments[0].payment_status == "completed"


def test_order_update_preserves_price_and_recalculates_total(
    db_session: Session,
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    order = create_order(
        db_session, make_order_data(customer, product), actor=TEST_AGENT
    )
    product.price = Decimal("15.00")
    db_session.commit()

    updated = update_order(
        db_session,
        order.id,
        OrderUpdate(quantity=Decimal("3.000")),
        actor=TEST_AGENT,
    )

    assert updated.unit_price == Decimal("12.50")
    assert updated.total_amount == Decimal("37.50")
    assert updated.balance_amount == Decimal("37.50")


def test_search_by_customer_and_order_number(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer = add_customer(db_session, "Morgan Lee")
    product = add_product(db_session)
    order = create_order(
        db_session, make_order_data(customer, product), actor=TEST_AGENT
    )
    actor = owner_actor(monkeypatch)

    assert [item.id for item in search_orders(db_session, "Morgan", actor=actor)] == [order.id]
    assert [item.id for item in search_orders(db_session, order.order_number, actor=actor)] == [
        order.id
    ]


def test_filter_by_status_and_delivery_date(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    target_date = date.today() + timedelta(days=2)
    matching = create_order(
        db_session,
        make_order_data(customer, product, delivery_date=target_date),
        actor=TEST_AGENT,
    )
    create_order(
        db_session,
        make_order_data(
            customer,
            product,
            quantity=Decimal("3"),
            delivery_date=target_date,
        ),
        actor=TEST_AGENT,
    )
    actor = owner_actor(monkeypatch)
    update_order_status(db_session, matching.id, "confirmed", actor=actor)

    filtered = filter_orders(
        db_session,
        status="confirmed",
        delivery_date=target_date,
        actor=actor,
    )
    assert [item.id for item in filtered] == [matching.id]


def test_possible_duplicate_requires_confirmation_but_can_be_overridden(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    data = make_order_data(customer, product)
    first = create_order(db_session, data, actor=TEST_AGENT)

    with pytest.raises(PossibleDuplicateOrderError) as error:
        create_order(db_session, data, actor=TEST_AGENT)
    assert first.order_number in str(error.value)

    second = create_order(
        db_session,
        data,
        actor=owner_actor(monkeypatch),
        allow_possible_duplicate=True,
    )
    assert second.id != first.id


def test_zero_and_negative_quantities_and_inactive_products_are_rejected(
    db_session: Session,
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    for quantity in ("0", "-1"):
        with pytest.raises(OrderValidationError):
            create_order(
                db_session,
                {
                    "customer_id": customer.id,
                    "product_id": product.id,
                    "quantity": quantity,
                },
                actor=TEST_AGENT,
            )

    product.is_active = False
    db_session.commit()
    with pytest.raises(OrderValidationError, match="active"):
        create_order(
            db_session, make_order_data(customer, product), actor=TEST_AGENT
        )


def test_negative_payment_and_unverified_payment_are_rejected(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    order = create_order(
        db_session, make_order_data(customer, product), actor=TEST_AGENT
    )

    with pytest.raises(OrderValidationError):
        record_payment(
            db_session,
            order.id,
            Decimal("-1.00"),
            payment_method="cash",
            verified=True,
            actor=owner_actor(monkeypatch),
        )
    with pytest.raises(OrderValidationError, match="confirmed as received"):
        record_payment(
            db_session,
            order.id,
            Decimal("1.00"),
            payment_method="cash",
            verified=False,
            actor=owner_actor(monkeypatch),
        )
    assert db_session.query(Payment).count() == 0


def test_overpayment_is_rejected_without_changing_order(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    order = create_order(
        db_session, make_order_data(customer, product), actor=TEST_AGENT
    )

    with pytest.raises(OrderValidationError, match="exceed"):
        record_payment(
            db_session,
            order.id,
            Decimal("25.01"),
            payment_method="cash",
            verified=True,
            actor=owner_actor(monkeypatch),
        )

    db_session.refresh(order)
    assert order.paid_amount == Decimal("0.00")
    assert db_session.query(Payment).count() == 0


def test_payment_updates_order_balance_and_status(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    order = create_order(
        db_session, make_order_data(customer, product), actor=TEST_AGENT
    )

    updated = record_payment(
        db_session,
        order.id,
        Decimal("25.00"),
        payment_method="bank_transfer",
        payment_reference="TX-100",
        verified=True,
        actor=owner_actor(monkeypatch),
    )

    assert updated.paid_amount == Decimal("25.00")
    assert updated.balance_amount == Decimal("0.00")
    assert updated.payment_status == "paid"
    assert updated.order_status == "new"
    assert updated.payments[0].payment_reference == "TX-100"


def test_invalid_status_transition_is_rejected(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    order = create_order(
        db_session, make_order_data(customer, product), actor=TEST_AGENT
    )

    with pytest.raises(InvalidOrderTransitionError):
        update_order_status(
            db_session, order.id, "delivered", actor=owner_actor(monkeypatch)
        )


def test_cancellation_requires_reason_and_keeps_order(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    order = create_order(
        db_session, make_order_data(customer, product), actor=TEST_AGENT
    )

    with pytest.raises(OrderValidationError, match="reason"):
        cancel_order(db_session, order.id, " ", actor=owner_actor(monkeypatch))

    cancelled = cancel_order(
        db_session,
        order.id,
        "Customer requested cancellation.",
        actor=owner_actor(monkeypatch),
    )
    assert cancelled.order_status == "cancelled"
    assert cancelled.cancellation_reason == "Customer requested cancellation."
    persisted = get_order_by_id(
        db_session, order.id, actor=owner_actor(monkeypatch)
    )
    assert persisted is not None
    assert persisted.id == order.id
    assert persisted.order_status == "cancelled"


def test_order_lifecycle_events_are_audited(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    order = create_order(
        db_session, make_order_data(customer, product), actor=TEST_AGENT
    )
    update_order(
        db_session,
        order.id,
        OrderUpdate(notes="TEST order update"),
        actor=owner_actor(monkeypatch),
    )
    update_order_status(
        db_session, order.id, "confirmed", actor=owner_actor(monkeypatch)
    )
    cancel_order(
        db_session,
        order.id,
        "TEST cancellation for audit verification",
        actor=owner_actor(monkeypatch),
    )

    event_types = set(
        db_session.scalars(
            select(AuditLog.event_type).where(
                AuditLog.entity_type == "order",
                AuditLog.entity_id == order.order_number,
            )
        ).all()
    )
    assert event_types == {
        "order_created",
        "order_updated",
        "order_status_updated",
        "order_cancelled",
    }


def test_order_summary_uses_persisted_records(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    target_date = date.today() + timedelta(days=1)
    order = create_order(
        db_session,
        make_order_data(customer, product, delivery_date=target_date),
        actor=TEST_AGENT,
    )
    record_payment(
        db_session,
        order.id,
        Decimal("5.00"),
        payment_method="cash",
        verified=True,
        actor=owner_actor(monkeypatch),
    )

    summary = get_order_summary(db_session, actor=owner_actor(monkeypatch))
    assert summary.total_orders == 1
    assert summary.tomorrow_deliveries == 1
    assert summary.pending_orders == 1
    assert summary.total_order_value == Decimal("25.00")
    assert summary.total_collected_amount == Decimal("5.00")
    assert summary.outstanding_balance == Decimal("20.00")


def test_order_summary_uses_configured_business_day_for_today_count(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORDERPILOT_BUSINESS_TIMEZONE", "Asia/Kolkata")
    customer = add_customer(db_session)
    product = add_product(db_session)
    order = create_order(
        db_session,
        make_order_data(customer, product),
        actor=TEST_AGENT,
    )
    order.created_at = datetime(2026, 1, 1, 19, 0, tzinfo=timezone.utc)
    db_session.commit()

    summary = get_order_summary(
        db_session, actor=owner_actor(monkeypatch), today=date(2026, 1, 2)
    )

    assert summary.today_orders == 1


def test_order_records_and_sensitive_operations_require_authorized_actors(
    db_session: Session,
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    data = make_order_data(customer, product)

    with pytest.raises(AuthorizationError):
        create_order(db_session, data)
    with pytest.raises(AuthorizationError):
        create_order(db_session, data, actor=customer_principal(customer.id))
    assert db_session.scalar(select(Order.id)) is None

    order = create_order(db_session, data, actor=TEST_AGENT)
    with pytest.raises(AuthorizationError):
        get_all_orders(db_session)
    with pytest.raises(AuthorizationError):
        get_order_by_id(db_session, order.id)
    with pytest.raises(AuthorizationError):
        get_order_by_number(db_session, order.order_number)
    with pytest.raises(AuthorizationError):
        get_orders_for_customer(db_session, customer.id)
    with pytest.raises(AuthorizationError):
        search_orders(db_session, order.order_number)
    with pytest.raises(AuthorizationError):
        filter_orders(db_session)
    with pytest.raises(AuthorizationError):
        get_order_summary(db_session)
    with pytest.raises(AuthorizationError):
        find_possible_duplicate_orders(
            db_session,
            customer_id=customer.id,
            product_id=product.id,
            quantity=Decimal("2"),
            delivery_date=None,
        )
    with pytest.raises(AuthorizationError):
        update_order(db_session, order.id, OrderUpdate(notes="Unauthorized"))
    with pytest.raises(AuthorizationError):
        update_order_status(db_session, order.id, "confirmed")
    with pytest.raises(AuthorizationError):
        record_payment(
            db_session,
            order.id,
            Decimal("1.00"),
            payment_method="cash",
            verified=True,
        )
    with pytest.raises(AuthorizationError):
        cancel_order(db_session, order.id, "Unauthorized cancellation")

    db_session.refresh(order)
    assert order.notes is None
    assert order.order_status == "new"
    assert order.paid_amount == Decimal("0.00")


def test_legacy_order_status_migration_preserves_order_and_payment(
    tmp_path,
) -> None:
    database_file = tmp_path / "legacy_orders.sqlite3"
    engine = create_database_engine(f"sqlite:///{database_file.as_posix()}")
    try:
        from backend.database import Base

        Base.metadata.create_all(bind=engine, tables=[Customer.__table__, Product.__table__])
        with engine.begin() as connection:
            connection.execute(
                Customer.__table__.insert().values(name="Legacy Customer")
            )
            connection.execute(
                Product.__table__.insert().values(
                    name="Legacy Product", price=Decimal("10.00"), unit="box"
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE orders (
                        id INTEGER PRIMARY KEY,
                        order_number VARCHAR(64) NOT NULL UNIQUE,
                        customer_id INTEGER NOT NULL REFERENCES customers(id),
                        product_id INTEGER NOT NULL REFERENCES products(id),
                        quantity NUMERIC(12, 3) NOT NULL CHECK (quantity > 0),
                        unit VARCHAR(32) NOT NULL,
                        delivery_date DATE,
                        delivery_time TIME,
                        delivery_address TEXT,
                        unit_price NUMERIC(12, 2) NOT NULL,
                        total_amount NUMERIC(12, 2) NOT NULL,
                        advance_amount NUMERIC(12, 2) NOT NULL,
                        paid_amount NUMERIC(12, 2) NOT NULL,
                        balance_amount NUMERIC(12, 2) NOT NULL,
                        payment_status VARCHAR(16) NOT NULL
                            CHECK (payment_status IN ('unpaid', 'partial', 'paid', 'refunded')),
                        order_status VARCHAR(16) NOT NULL
                            CHECK (order_status IN ('pending', 'confirmed', 'preparing', 'ready', 'delivered', 'cancelled')),
                        notes TEXT,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO orders (
                        id, order_number, customer_id, product_id, quantity, unit,
                        unit_price, total_amount, advance_amount, paid_amount,
                        balance_amount, payment_status, order_status, created_at,
                        updated_at
                    ) VALUES (
                        1, 'ORD-2024-0001', 1, 1, 1, 'box', 10, 10, 0, 0,
                        10, 'unpaid', 'pending', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE payments (
                        id INTEGER PRIMARY KEY,
                        order_id INTEGER NOT NULL REFERENCES orders(id),
                        amount NUMERIC(12, 2) NOT NULL,
                        payment_method VARCHAR(32) NOT NULL,
                        payment_reference VARCHAR(128),
                        payment_status VARCHAR(16) NOT NULL,
                        created_at DATETIME NOT NULL
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO payments (
                        id, order_id, amount, payment_method, payment_status, created_at
                    ) VALUES (1, 1, 2, 'cash', 'completed', CURRENT_TIMESTAMP)
                    """
                )
            )

        initialize_database(engine)
        with create_session_factory(engine)() as session:
            migrated = session.get(Order, 1)
            assert migrated is not None
            assert migrated.order_status == "new"
            assert migrated.payment_status == "pending"
            assert migrated.cancellation_reason is None
            assert session.query(Payment).count() == 1
    finally:
        engine.dispose()
