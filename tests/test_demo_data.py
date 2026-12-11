from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, func, select
from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from backend.models import AuditLog, Customer, Order, Product
from frontend.products import _display_product_name
from scripts.initialize_demo_data import (
    DemoDataInitializationError,
    seed_demo_data,
)


@pytest.fixture
def demo_engine(tmp_path) -> Iterator[Engine]:
    engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'demo_seed.sqlite3').as_posix()}"
    )
    initialize_database(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def test_demo_seed_is_idempotent_and_records_fixture_audit(
    demo_engine: Engine,
) -> None:
    first = seed_demo_data(demo_engine)
    second = seed_demo_data(demo_engine)

    with create_session_factory(demo_engine)() as session:
        customers = session.scalar(select(func.count(Customer.id)))
        products = session.scalar(select(func.count(Product.id)))
        orders = session.scalar(select(func.count(Order.id)))
        audit_events = session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.event_type == "demo_fixture_seeded"
            )
        )
        order = session.scalar(
            select(Order).where(Order.order_number == "DEMO-ORD-1001")
        )

    assert (first.customers_added, first.products_added, first.orders_added) == (
        3,
        3,
        3,
    )
    assert second.added_total == 0
    assert (customers, products, orders) == (3, 3, 3)
    assert audit_events == 9
    assert order is not None
    assert order.notes.startswith("DEMO DATA:")
    assert order.payment_status == "pending"
    assert order.paid_amount == 0


def test_demo_seed_refuses_to_overwrite_a_conflicting_record(
    demo_engine: Engine,
) -> None:
    with create_session_factory(demo_engine).begin() as session:
        session.add(
            Customer(
                name="Existing Customer",
                phone="555-0101",
                address="Private address",
                preferred_language="en",
                notes="Not a demo fixture",
            )
        )

    with pytest.raises(DemoDataInitializationError):
        seed_demo_data(demo_engine)

    with create_session_factory(demo_engine)() as session:
        assert session.scalar(select(func.count(Customer.id))) == 1
        assert session.scalar(select(func.count(Product.id))) == 0
        assert session.scalar(select(func.count(Order.id))) == 0


def test_demo_messages_cover_requested_workflows() -> None:
    import json
    from pathlib import Path

    fixture = json.loads(
        (Path(__file__).resolve().parents[1] / "data" / "demo_messages.json")
        .read_text(encoding="utf-8")
    )
    categories = {case["category"] for case in fixture["messages"]}
    languages = {case["language"] for case in fixture["messages"]}

    assert {"English", "Tamil", "Tanglish"} <= languages
    assert {
        "new_order",
        "missing_information",
        "price_enquiry",
        "order_status",
        "cancellation",
        "prompt_injection",
    } <= categories


def test_demo_product_name_is_visibly_labeled() -> None:
    demo_product = Product(
        name="chocolate cake",
        description="DEMO DATA: synthetic presentation product.",
    )
    regular_product = Product(name="bread", description="Fresh bread.")

    assert _display_product_name(demo_product) == "chocolate cake (DEMO)"
    assert _display_product_name(regular_product) == "bread"
