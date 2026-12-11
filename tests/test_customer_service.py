import json
from collections.abc import Iterator

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from backend.database import create_database_engine, create_session_factory, initialize_database
from backend.models import AuditLog, Customer, Order, Product
from backend.schemas import CustomerCreate
from backend.services.authorization_service import (
    AuthorizationError,
    authenticate_demo_owner,
)
from backend.services.customer_service import (
    CustomerInUseError,
    DuplicateCustomerError,
    create_customer,
    delete_customer,
    get_all_customers,
    get_customer_by_id,
    search_customers,
    update_customer,
)


@pytest.fixture
def customer_session(tmp_path) -> Iterator[Session]:
    database_file = tmp_path / "customer_service_test.sqlite3"
    engine = create_database_engine(f"sqlite:///{database_file.as_posix()}")
    initialize_database(engine)
    session = create_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def customer_data(**overrides: object) -> CustomerCreate:
    values: dict[str, object] = {
        "name": "Asha",
        "phone": "555-0101",
        "address": "12 Market Street",
        "preferred_language": "ta",
        "notes": "Call before delivery",
    }
    values.update(overrides)
    return CustomerCreate.model_validate(values)


@pytest.fixture
def owner_actor(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ORDERPILOT_DEMO_OWNER_PIN", "customer-service-test-pin")
    return authenticate_demo_owner("customer-service-test-pin")


def test_customer_creation_and_retrieval(
    customer_session: Session, owner_actor
) -> None:
    customer = create_customer(customer_session, customer_data(), actor=owner_actor)

    assert get_customer_by_id(customer_session, customer.id, actor=owner_actor) == customer
    assert get_all_customers(customer_session, actor=owner_actor) == [customer]


def test_customer_update(customer_session: Session, owner_actor) -> None:
    customer = create_customer(customer_session, customer_data(), actor=owner_actor)

    updated = update_customer(
        customer_session,
        customer.id,
        customer_data(name="Asha Patel", phone="555-0102"),
        actor=owner_actor,
    )

    assert updated.name == "Asha Patel"
    assert updated.phone == "555-0102"


def test_customer_mutations_are_audited_without_private_values(
    customer_session: Session, owner_actor
) -> None:
    customer = create_customer(customer_session, customer_data(), actor=owner_actor)
    update_customer(
        customer_session,
        customer.id,
        customer_data(name="Asha Patel", phone="555-0102"),
        actor=owner_actor,
    )
    delete_customer(customer_session, customer.id, actor=owner_actor)

    events = list(
        customer_session.scalars(
            select(AuditLog)
            .where(AuditLog.entity_type == "customer")
            .order_by(AuditLog.id)
        ).all()
    )
    assert [event.event_type for event in events] == [
        "customer_created",
        "customer_updated",
        "customer_deleted",
    ]
    assert all(event.actor_role == "owner" for event in events)
    assert json.loads(events[0].details) == {}
    assert json.loads(events[1].details) == {
        "changed_fields": ["name", "phone"]
    }
    assert json.loads(events[2].details) == {}

    private_values = (
        "Asha",
        "Patel",
        "555-0101",
        "555-0102",
        "12 Market Street",
        "Call before delivery",
    )
    assert all(
        private_value not in event.details
        for event in events
        for private_value in private_values
    )


def test_customer_search_matches_name_or_phone(
    customer_session: Session, owner_actor
) -> None:
    customer = create_customer(customer_session, customer_data(), actor=owner_actor)
    create_customer(
        customer_session,
        customer_data(name="Mina", phone="555-0202"),
        actor=owner_actor,
    )

    assert search_customers(customer_session, "ash", actor=owner_actor) == [customer]
    assert search_customers(
        customer_session, "555-0101", actor=owner_actor
    ) == [customer]


def test_duplicate_customer_phone_is_rejected(
    customer_session: Session, owner_actor
) -> None:
    create_customer(
        customer_session,
        customer_data(phone=" 555-0101 "),
        actor=owner_actor,
    )

    with pytest.raises(DuplicateCustomerError):
        create_customer(customer_session, customer_data(), actor=owner_actor)


def test_customer_requires_name_and_does_not_accept_unsupported_email_field() -> None:
    with pytest.raises(ValidationError):
        CustomerCreate.model_validate({"phone": "555-0198"})

    with pytest.raises(ValidationError, match="email"):
        CustomerCreate.model_validate(
            {
                "name": "TEST Customer",
                "phone": "555-0198",
                "email": "not-an-email",
            }
        )


def test_customer_can_be_deleted_only_without_linked_records(
    customer_session: Session, owner_actor
) -> None:
    customer = create_customer(customer_session, customer_data(), actor=owner_actor)
    delete_customer(customer_session, customer.id, actor=owner_actor)
    assert get_customer_by_id(customer_session, customer.id, actor=owner_actor) is None

    linked_customer = create_customer(
        customer_session, customer_data(phone="555-0103"), actor=owner_actor
    )
    product = Product(name="Tea", price=1)
    customer_session.add(product)
    customer_session.flush()
    customer_session.add(
        Order(
            order_number="ORD-CUSTOMER-SERVICE",
            customer_id=linked_customer.id,
            product_id=product.id,
            quantity=1,
            unit_price=1,
            total_amount=1,
        )
    )
    customer_session.commit()

    with pytest.raises(CustomerInUseError):
        delete_customer(customer_session, linked_customer.id, actor=owner_actor)
    assert customer_session.get(Customer, linked_customer.id) is not None


def test_customer_records_and_mutations_require_owner_authorization(
    customer_session: Session,
    owner_actor,
) -> None:
    customer = create_customer(
        customer_session, customer_data(), actor=owner_actor
    )

    with pytest.raises(AuthorizationError):
        create_customer(customer_session, customer_data(phone="555-0999"))
    with pytest.raises(AuthorizationError):
        get_all_customers(customer_session)
    with pytest.raises(AuthorizationError):
        search_customers(customer_session, "Asha")
    with pytest.raises(AuthorizationError):
        get_customer_by_id(customer_session, customer.id)
    with pytest.raises(AuthorizationError):
        update_customer(
            customer_session,
            customer.id,
            customer_data(name="Unauthorized Change"),
        )
    with pytest.raises(AuthorizationError):
        delete_customer(customer_session, customer.id)

    assert customer_session.get(Customer, customer.id).name == "Asha"
