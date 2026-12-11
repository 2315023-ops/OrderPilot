from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from backend.models import Approval, Customer, Order, Product
from frontend.agent_console import (
    AgentConsoleProcessingError,
    process_agent_message,
)

FIXED_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


@pytest.fixture
def console_session(tmp_path) -> Iterator[Session]:
    engine: Engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'agent_console.sqlite3').as_posix()}"
    )
    initialize_database(engine)
    session = create_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _customer(session: Session, *, address: str | None = "12 Main Street") -> Customer:
    customer = Customer(
        name="Console Customer",
        phone="555-0123",
        address=address,
        preferred_language="en",
    )
    session.add(customer)
    session.flush()
    return customer


def _product(session: Session, price: Decimal) -> Product:
    product = Product(name="Chocolate Cake", price=price, unit="kg")
    session.add(product)
    session.flush()
    return product


def test_agent_console_returns_missing_fields_and_clarification_without_order(
    console_session: Session,
) -> None:
    customer = _customer(console_session, address=None)
    _product(console_session, Decimal("20.00"))

    result = process_agent_message(
        console_session,
        "I need 2 kg chocolate cake tomorrow.",
        verified_customer_id=customer.id,
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )

    assert result.intent == "new_order"
    assert result.execution_status == "awaiting_details"
    assert "delivery_address" in result.missing_fields
    assert result.customer_response
    assert result.order_id is None
    assert console_session.scalar(select(Order.id)) is None


def test_agent_console_flags_ambiguous_details_and_does_not_create_order(
    console_session: Session,
) -> None:
    customer = _customer(console_session)
    _product(console_session, Decimal("20.00"))

    result = process_agent_message(
        console_session,
        "Please deliver 2 kg chocolate cake next week to 23 Oak Street.",
        verified_customer_id=customer.id,
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )

    assert result.execution_status == "awaiting_details"
    assert "delivery_date" in result.missing_fields
    assert result.extracted_data["ambiguous_fields"] == ["delivery_date"]
    assert result.order_id is None
    assert console_session.scalar(select(Order.id)) is None


def test_ambiguous_unknown_message_requests_clarification_without_order(
    console_session: Session,
) -> None:
    _customer(console_session)
    _product(console_session, Decimal("20.00"))

    result = process_agent_message(
        console_session,
        "Send it tomorrow.",
        verified_customer_id=None,
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )

    assert result.intent == "unknown"
    assert result.execution_status == "awaiting_details"
    assert result.customer_response
    assert "clarify" in result.customer_response.casefold()
    assert result.order_id is None
    assert console_session.scalar(select(Order.id)) is None


def test_unknown_product_is_held_for_owner_without_creating_order(
    console_session: Session,
) -> None:
    customer = _customer(console_session)
    _product(console_session, Decimal("20.00"))

    result = process_agent_message(
        console_session,
        "I need 2 kg sugar tomorrow to 12 Main Street.",
        verified_customer_id=customer.id,
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )

    assert result.intent == "new_order"
    assert result.execution_status == "awaiting_owner"
    assert result.next_action == "verify_requested_product"
    assert result.order_id is None
    assert console_session.scalar(select(Order.id)) is None


def test_agent_console_high_value_action_uses_pending_approval(
    console_session: Session,
) -> None:
    customer = _customer(console_session)
    _product(console_session, Decimal("6000.00"))

    result = process_agent_message(
        console_session,
        "Please deliver 2 kg chocolate cake tomorrow to 23 Oak Street.",
        verified_customer_id=customer.id,
        demo_mode=True,
        now=FIXED_NOW,
        timezone_name="Asia/Kolkata",
    )

    approval = console_session.get(Approval, result.approval_id)
    assert result.approval_required is True
    assert result.execution_status == "awaiting_owner"
    assert result.order_id is None
    assert approval is not None
    assert approval.approval_status == "pending"
    assert console_session.scalar(select(Order.id)) is None


def test_agent_console_database_failure_has_safe_error(
    console_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_orchestration(*args, **kwargs):
        raise SQLAlchemyError("database path and credentials must not be shown")

    monkeypatch.setattr("frontend.agent_console.orchestrate_message", fail_orchestration)

    with pytest.raises(AgentConsoleProcessingError) as error:
        process_agent_message(
            console_session,
            "Hello",
            verified_customer_id=None,
            demo_mode=True,
        )

    assert "database" in str(error.value).lower()
    assert "credentials" not in str(error.value).lower()
