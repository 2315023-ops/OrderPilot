from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database import create_database_engine, create_session_factory, initialize_database
from backend.models import AuditLog, Customer, Order, Product
from backend.schemas import ProductCreate
from backend.services.authorization_service import authenticate_demo_owner
from backend.services.product_service import (
    DuplicateActiveProductError,
    ProductValidationError,
    create_product,
    deactivate_product,
    get_active_products,
    get_all_products,
    get_product_by_id,
    search_products,
    update_product,
)


@pytest.fixture
def product_session(tmp_path) -> Iterator[Session]:
    database_file = tmp_path / "product_service_test.sqlite3"
    engine = create_database_engine(f"sqlite:///{database_file.as_posix()}")
    initialize_database(engine)
    session = create_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def owner_actor(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ORDERPILOT_DEMO_OWNER_PIN", "unit-test-owner-pin")
    return authenticate_demo_owner("unit-test-owner-pin")


def product_data(**overrides: object) -> ProductCreate:
    values: dict[str, object] = {
        "name": "Filter Coffee",
        "description": "Ground coffee",
        "price": "8.50",
        "unit": "box",
        "is_active": True,
    }
    values.update(overrides)
    return ProductCreate.model_validate(values)


def test_product_creation_and_retrieval(product_session: Session, owner_actor) -> None:
    product = create_product(product_session, product_data(), actor=owner_actor)

    assert get_product_by_id(product_session, product.id) == product
    assert get_all_products(product_session) == [product]
    assert get_active_products(product_session) == [product]


def test_product_price_update(product_session: Session, owner_actor) -> None:
    product = create_product(product_session, product_data(), actor=owner_actor)

    updated = update_product(
        product_session,
        product.id,
        product_data(price="9.25"),
        actor=owner_actor,
    )

    assert updated.price == 9.25


def test_product_search_by_name(product_session: Session, owner_actor) -> None:
    product = create_product(product_session, product_data(), actor=owner_actor)
    create_product(
        product_session,
        product_data(name="Green Tea", price="3.00"),
        actor=owner_actor,
    )

    assert search_products(product_session, "coffee") == [product]


def test_product_deactivation_preserves_product(
    product_session: Session, owner_actor
) -> None:
    product = create_product(product_session, product_data(), actor=owner_actor)

    deactivated = deactivate_product(product_session, product.id)

    assert deactivated.is_active is False
    assert get_active_products(product_session) == []
    assert get_product_by_id(product_session, product.id) is deactivated


def test_invalid_price_is_rejected(product_session: Session) -> None:
    with pytest.raises(ProductValidationError):
        create_product(
            product_session,
            {
                "name": "Invalid product",
                "price": "-1.00",
                "unit": "piece",
            },
        )


def test_zero_price_is_allowed(product_session: Session, owner_actor) -> None:
    product = create_product(
        product_session,
        product_data(price="0.00"),
        actor=owner_actor,
    )

    assert product.price == 0


def test_missing_product_name_is_rejected(product_session: Session) -> None:
    with pytest.raises(ProductValidationError):
        create_product(
            product_session,
            {"name": " ", "price": "8.50"},
        )


def test_duplicate_active_product_name_is_rejected(
    product_session: Session, owner_actor
) -> None:
    create_product(product_session, product_data(), actor=owner_actor)

    with pytest.raises(DuplicateActiveProductError):
        create_product(
            product_session,
            product_data(name=" filter coffee "),
            actor=owner_actor,
        )


def test_inactive_product_name_can_be_reused(
    product_session: Session, owner_actor
) -> None:
    product = create_product(product_session, product_data(), actor=owner_actor)
    deactivate_product(product_session, product.id)

    replacement = create_product(
        product_session, product_data(), actor=owner_actor
    )

    assert replacement.is_active is True
    assert len(get_active_products(product_session)) == 1


def test_product_changes_are_audited(product_session: Session, owner_actor) -> None:
    product = create_product(product_session, product_data(), actor=owner_actor)
    update_product(
        product_session,
        product.id,
        product_data(name="Updated TEST Coffee"),
        actor=owner_actor,
    )
    deactivate_product(product_session, product.id, actor=owner_actor)

    event_types = set(
        product_session.scalars(
            select(AuditLog.event_type).where(AuditLog.entity_type == "product")
        ).all()
    )
    assert event_types == {
        "product_created",
        "product_updated",
        "product_availability_updated",
    }


def test_product_linked_to_order_cannot_be_deleted(
    product_session: Session, owner_actor
) -> None:
    product = create_product(product_session, product_data(), actor=owner_actor)
    customer = Customer(name="TEST Product Deletion Customer")
    product_session.add(customer)
    product_session.flush()
    order = Order(
        order_number="TEST-PRODUCT-DELETE",
        customer_id=customer.id,
        product_id=product.id,
        quantity=1,
        unit=product.unit,
        unit_price=product.price,
        total_amount=product.price,
    )
    product_session.add(order)
    product_session.commit()

    with pytest.raises(IntegrityError):
        product_session.execute(delete(Product).where(Product.id == product.id))
        product_session.commit()
    product_session.rollback()

    assert get_product_by_id(product_session, product.id) is not None
