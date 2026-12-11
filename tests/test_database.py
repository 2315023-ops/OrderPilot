from collections.abc import Iterator
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import backend.database as database
from backend.database import (
    create_database_engine,
    create_session_factory,
    get_db,
    initialize_database,
)
from backend.models import (
    AgentSetting,
    Customer,
    Order,
    Payment,
    Product,
    Reminder,
)
from backend.schemas import OrderCreate, PaymentCreate


@pytest.fixture
def test_engine(tmp_path) -> Iterator[Engine]:
    database_file = tmp_path / "orderpilot_test.sqlite3"
    test_engine = create_database_engine(f"sqlite:///{database_file.as_posix()}")
    initialize_database(test_engine)
    try:
        yield test_engine
    finally:
        test_engine.dispose()


@pytest.fixture
def db_session(test_engine: Engine) -> Iterator[Session]:
    session_factory = create_session_factory(test_engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


def add_customer(session: Session) -> Customer:
    customer = Customer(name="Test Customer", phone="555-0100")
    session.add(customer)
    session.flush()
    return customer


def add_product(session: Session) -> Product:
    product = Product(name="Test Product", price=Decimal("12.50"), unit="item")
    session.add(product)
    session.flush()
    return product


def make_order(
    session: Session,
    customer: Customer,
    product: Product,
    *,
    order_number: str = "ORD-TEST-001",
    quantity: Decimal = Decimal("2.000"),
    total_amount: Decimal = Decimal("25.00"),
    paid_amount: Decimal = Decimal("0.00"),
    advance_amount: Decimal = Decimal("0.00"),
) -> Order:
    return Order(
        order_number=order_number,
        customer_id=customer.id,
        product_id=product.id,
        quantity=quantity,
        unit="item",
        unit_price=Decimal("12.50"),
        total_amount=total_amount,
        paid_amount=paid_amount,
        advance_amount=advance_amount,
    )


def test_initialization_creates_tables_and_preserves_existing_rows(
    test_engine: Engine, db_session: Session
) -> None:
    expected_tables = {
        "customers",
        "products",
        "orders",
        "conversations",
        "messages",
        "payments",
        "approvals",
        "reminders",
        "daily_business_summaries",
        "automation_job_runs",
        "automation_scheduler_state",
        "audit_logs",
        "agent_settings",
    }
    assert expected_tables.issubset(set(inspect(test_engine).get_table_names()))

    customer = Customer(name="Keep This Customer")
    db_session.add(customer)
    db_session.commit()
    initialize_database(test_engine)

    assert db_session.scalar(
        select(Customer).where(Customer.id == customer.id)
    ).name == "Keep This Customer"


def test_reminder_migration_preserves_existing_rows(tmp_path) -> None:
    engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'legacy_reminder.sqlite3').as_posix()}"
    )
    initialize_database(engine)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        customer = Customer(name="Migration customer")
        product = Product(name="Migration product", price=Decimal("10.00"))
        session.add_all((customer, product))
        session.flush()
        order = Order(
            order_number="ORD-MIGRATION-1",
            customer_id=customer.id,
            product_id=product.id,
            quantity=Decimal("1"),
            unit="unit",
            unit_price=Decimal("10.00"),
            total_amount=Decimal("10.00"),
        )
        session.add(order)
        session.flush()
        reminder = Reminder(
            order_id=order.id,
            reminder_type="legacy_reminder",
            scheduled_at=datetime.now(timezone.utc),
            sent_at=datetime.now(timezone.utc),
            status="sent",
            delivery_status="sent",
            delivery_channel="telegram",
        )
        session.add(reminder)
        session.commit()
        reminder_id = reminder.id

    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE reminders__legacy ("
            "id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL, "
            "reminder_type VARCHAR(64) NOT NULL, scheduled_at DATETIME NOT NULL, "
            "sent_at DATETIME, status VARCHAR(16) NOT NULL DEFAULT 'scheduled', "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE RESTRICT)"
        )
        connection.exec_driver_sql(
            "INSERT INTO reminders__legacy "
            "(id, order_id, reminder_type, scheduled_at, sent_at, status, created_at) "
            "SELECT id, order_id, reminder_type, scheduled_at, sent_at, status, created_at "
            "FROM reminders"
        )
        connection.exec_driver_sql("DROP TABLE reminders")
        connection.exec_driver_sql(
            "ALTER TABLE reminders__legacy RENAME TO reminders"
        )

    initialize_database(engine)
    with session_factory() as session:
        migrated = session.get(Reminder, reminder_id)
        assert migrated is not None
        assert migrated.reminder_type == "legacy_reminder"
        assert migrated.status == "sent"
        assert migrated.delivery_status == "sent"
        assert migrated.delivery_channel == "legacy"
    engine.dispose()


def test_customer_insertion_and_retrieval(db_session: Session) -> None:
    customer = Customer(name="Samira", preferred_language="ar")
    db_session.add(customer)
    db_session.commit()

    retrieved = db_session.scalar(
        select(Customer).where(Customer.name == "Samira")
    )
    assert retrieved is not None
    assert retrieved.preferred_language == "ar"


def test_product_insertion_and_retrieval(db_session: Session) -> None:
    product = Product(name="Tea", price=Decimal("3.25"), unit="box")
    db_session.add(product)
    db_session.commit()

    retrieved = db_session.scalar(select(Product).where(Product.name == "Tea"))
    assert retrieved is not None
    assert retrieved.price == Decimal("3.25")
    assert retrieved.is_active is True


def test_order_creation_has_customer_and_product_relationships(
    db_session: Session,
) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    order = make_order(
        db_session,
        customer,
        product,
        paid_amount=Decimal("5.00"),
        advance_amount=Decimal("2.00"),
    )
    db_session.add(order)
    db_session.commit()

    assert order.customer.name == "Test Customer"
    assert order.product.name == "Test Product"
    assert order.balance_amount == Decimal("20.00")
    assert order in customer.orders


def test_duplicate_order_number_is_rejected(db_session: Session) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    db_session.add(make_order(db_session, customer, product))
    db_session.commit()
    db_session.add(make_order(db_session, customer, product))

    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_invalid_order_quantity_is_rejected(db_session: Session) -> None:
    with pytest.raises(ValidationError):
        OrderCreate(
            order_number="ORD-INVALID",
            customer_id=1,
            product_id=1,
            quantity=Decimal("0"),
            unit_price=Decimal("1.00"),
            total_amount=Decimal("1.00"),
        )

    customer = add_customer(db_session)
    product = add_product(db_session)
    db_session.add(
        make_order(
            db_session,
            customer,
            product,
            quantity=Decimal("0"),
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_payment_and_balance_validation(db_session: Session) -> None:
    customer = add_customer(db_session)
    product = add_product(db_session)
    order = make_order(
        db_session,
        customer,
        product,
        total_amount=Decimal("25.00"),
        paid_amount=Decimal("10.00"),
        advance_amount=Decimal("5.00"),
    )
    db_session.add(order)
    db_session.flush()

    payment_data = PaymentCreate(
        order_id=order.id,
        amount=Decimal("10.00"),
        payment_method="cash",
        payment_status="completed",
    )
    payment = Payment(**payment_data.model_dump())
    db_session.add(payment)
    db_session.commit()

    assert order.balance_amount == Decimal("15.00")
    assert order.payments[0].amount == Decimal("10.00")
    with pytest.raises(ValidationError):
        PaymentCreate(order_id=order.id, amount=Decimal("-1.00"))


def test_order_schema_rejects_overpayment_and_derives_balance() -> None:
    order = OrderCreate(
        order_number="ORD-VALID",
        customer_id=1,
        product_id=1,
        quantity=Decimal("1"),
        unit_price=Decimal("25.00"),
        total_amount=Decimal("25.00"),
        paid_amount=Decimal("10.00"),
        advance_amount=Decimal("5.00"),
    )
    assert order.balance_amount == Decimal("15.00")

    with pytest.raises(ValidationError):
        OrderCreate(
            order_number="ORD-OVERPAID",
            customer_id=1,
            product_id=1,
            quantity=Decimal("1"),
            unit_price=Decimal("25.00"),
            total_amount=Decimal("25.00"),
            paid_amount=Decimal("26.00"),
        )


def test_database_session_is_closed_when_dependency_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TrackedSession:
        closed = False

        def close(self) -> None:
            self.closed = True

    tracked_session = TrackedSession()
    monkeypatch.setattr(database, "SessionLocal", lambda: tracked_session)
    session_dependency = get_db()

    assert next(session_dependency) is tracked_session
    session_dependency.close()
    assert tracked_session.closed is True


def test_agent_settings_reject_sensitive_credential_keys(
    db_session: Session,
) -> None:
    with pytest.raises(ValueError, match="stored outside the database"):
        db_session.add(
            AgentSetting(setting_key="telegram_bot_token", setting_value="x")
        )
