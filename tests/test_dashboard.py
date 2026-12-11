from collections.abc import Iterator
from datetime import date, datetime, time, timezone
from decimal import Decimal

import pytest
from sqlalchemy import Engine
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
    Order,
    Payment,
    Product,
    Reminder,
)
from backend.services.authorization_service import authenticate_demo_owner
from frontend.dashboard import load_dashboard_data


@pytest.fixture
def dashboard_session(tmp_path) -> Iterator[Session]:
    engine: Engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'dashboard.sqlite3').as_posix()}"
    )
    initialize_database(engine)
    session = create_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def owner_actor(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ORDERPILOT_DEMO_OWNER_PIN", "dashboard-test-owner-pin")
    return authenticate_demo_owner("dashboard-test-owner-pin")


def _create_order(
    session: Session,
    *,
    order_number: str,
    customer: Customer,
    product: Product,
    created_at: datetime,
    order_status: str = "new",
    total: Decimal = Decimal("100.00"),
    paid: Decimal = Decimal("0.00"),
    delivery_date: date | None = None,
) -> Order:
    order = Order(
        order_number=order_number,
        customer_id=customer.id,
        product_id=product.id,
        quantity=Decimal("2"),
        unit="kg",
        delivery_date=delivery_date,
        delivery_time=time(10, 0) if delivery_date else None,
        delivery_address="Test address",
        unit_price=total / Decimal("2"),
        total_amount=total,
        advance_amount=paid,
        paid_amount=paid,
        balance_amount=total - paid,
        payment_status=(
            "paid" if paid == total else "partially_paid" if paid else "pending"
        ),
        order_status=order_status,
        created_at=created_at,
    )
    session.add(order)
    session.flush()
    return order


def _business_records(session: Session) -> tuple[Customer, Customer, Product]:
    first_customer = Customer(name="Asha", preferred_language="en")
    second_customer = Customer(name="Ravi", preferred_language="en")
    product = Product(name="Cake", price=Decimal("50.00"), unit="kg")
    session.add_all((first_customer, second_customer, product))
    session.flush()
    return first_customer, second_customer, product


def test_dashboard_metrics_use_persisted_records_and_selected_dates(
    dashboard_session: Session,
    owner_actor,
) -> None:
    first, second, product = _business_records(dashboard_session)
    delivered = _create_order(
        dashboard_session,
        order_number="ORD-1",
        customer=first,
        product=product,
        created_at=datetime(2026, 1, 2, 6, tzinfo=timezone.utc),
        order_status="delivered",
        total=Decimal("100.00"),
        paid=Decimal("80.00"),
    )
    _create_order(
        dashboard_session,
        order_number="ORD-2",
        customer=second,
        product=product,
        created_at=datetime(2026, 1, 1, 17, tzinfo=timezone.utc),
        total=Decimal("50.00"),
        delivery_date=date(2026, 1, 4),
    )
    cancelled = _create_order(
        dashboard_session,
        order_number="ORD-3",
        customer=first,
        product=product,
        created_at=datetime(2026, 1, 2, 8, tzinfo=timezone.utc),
        order_status="cancelled",
        total=Decimal("25.00"),
    )
    dashboard_session.add(
        Payment(
            order_id=delivered.id,
            amount=Decimal("80.00"),
            payment_method="cash",
            payment_status="completed",
            created_at=datetime(2026, 1, 2, 7, tzinfo=timezone.utc),
        )
    )
    dashboard_session.flush()

    data = load_dashboard_data(
        dashboard_session,
        start_date=date(2026, 1, 2),
        end_date=date(2026, 1, 2),
        actor=owner_actor,
        today=date(2026, 1, 2),
    )

    assert data.total_orders == 3
    assert data.orders_received_today == 2
    assert data.pending_orders == 1
    assert data.completed_orders == 1
    assert data.cancelled_orders == 1
    assert data.total_order_value == Decimal("150.00")
    assert data.verified_payments_received == Decimal("80.00")
    assert data.outstanding_balance == Decimal("70.00")
    assert data.active_customers == 1
    assert data.orders_over_time == [{"date": "2026-01-02", "orders": 2}]
    assert data.status_distribution == [
        {"status": "Cancelled", "orders": 1},
        {"status": "Completed", "orders": 1},
    ]
    assert data.top_products == [{"product": "Cake", "orders": 1}]
    assert cancelled.order_status == "cancelled"


def test_empty_dashboard_has_zero_metrics_and_no_fake_chart_rows(
    dashboard_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    owner_actor,
) -> None:
    monkeypatch.setenv("GOOGLE_SHEETS_ENABLED", "false")
    monkeypatch.delenv("GOOGLE_SHEETS_SPREADSHEET_ID", raising=False)
    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_FILE", raising=False)

    data = load_dashboard_data(
        dashboard_session,
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 7),
        actor=owner_actor,
        today=date(2026, 1, 2),
    )

    assert data.total_orders == 0
    assert data.total_order_value == Decimal("0.00")
    assert data.verified_payments_received == Decimal("0.00")
    assert data.outstanding_balance == Decimal("0.00")
    assert data.orders_over_time == []
    assert data.status_distribution == []
    assert data.top_products == []
    assert data.recent_orders == []
    assert data.low_stock_products is None
    assert data.google_sheets.connection_status == "Disabled"
    assert data.google_sheets.pending_count == 0
    assert data.google_sheets.failed_count == 0


def test_dashboard_exposes_recent_owner_activity_and_upcoming_deliveries(
    dashboard_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORDERPILOT_DEMO_OWNER_PIN", "dashboard-test-pin")
    actor = authenticate_demo_owner("dashboard-test-pin")
    customer, _, product = _business_records(dashboard_session)
    order = _create_order(
        dashboard_session,
        order_number="ORD-UPCOMING",
        customer=customer,
        product=product,
        created_at=datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
        delivery_date=date(2026, 1, 5),
    )
    dashboard_session.add_all(
        (
            Approval(
                order_id=order.id,
                action_type="high_value_order_creation",
                requested_by="agent:orderpilot",
                requested_by_role="agent",
                approval_status="pending",
            ),
            AuditLog(
                event_type="order_created",
                entity_type="order",
                entity_id=str(order.id),
                action="create_order",
                result="success",
            ),
            Reminder(
                order_id=order.id,
                reminder_type="payment_due",
                scheduled_at=datetime(2026, 1, 2, 12, tzinfo=timezone.utc),
                status="scheduled",
                delivery_status="pending",
            ),
            Reminder(
                order_id=order.id,
                reminder_type="delivery_attention",
                scheduled_at=datetime(2026, 1, 2, 12, tzinfo=timezone.utc),
                status="failed",
                delivery_status="failed",
                failure_reason="Temporary test failure",
            ),
        )
    )
    dashboard_session.flush()

    data = load_dashboard_data(
        dashboard_session,
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 7),
        actor=actor,
        today=date(2026, 1, 2),
    )

    assert data.pending_owner_approvals == 1
    assert len(data.pending_approvals) == 1
    assert data.pending_approvals[0]["action"] == "High Value Order Creation"
    assert data.upcoming_deliveries[0]["order_number"] == "ORD-UPCOMING"
    assert data.recent_orders[0]["order_number"] == "ORD-UPCOMING"
    assert data.recent_audit_activities[0]["event"] == "Order Created"
    assert data.pending_reminders[0]["order_number"] == "ORD-UPCOMING"
    assert data.failed_reminders[0]["status"] == "failed"


def test_date_range_validation_is_explicit(
    dashboard_session: Session,
    owner_actor,
) -> None:
    with pytest.raises(ValueError, match="start date"):
        load_dashboard_data(
            dashboard_session,
            start_date=date(2026, 1, 2),
            end_date=date(2026, 1, 1),
            actor=owner_actor,
        )
