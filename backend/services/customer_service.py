"""Database operations for customer management."""

import logging
from collections.abc import Mapping

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.models import Conversation, Customer, Order
from backend.schemas import CustomerCreate
from backend.services.audit_service import add_audit_event
from backend.services.authorization_service import (
    ActorPrincipal,
    require_customer_access,
    require_owner,
)

logger = logging.getLogger(__name__)


class CustomerServiceError(RuntimeError):
    """Base error for customer service operations."""


class CustomerValidationError(CustomerServiceError):
    """Raised when customer input is invalid."""


class CustomerNotFoundError(CustomerServiceError):
    """Raised when a requested customer does not exist."""


class DuplicateCustomerError(CustomerServiceError):
    """Raised when a phone number is already assigned to a customer."""


class CustomerInUseError(CustomerServiceError):
    """Raised when a customer still has related records."""


def _validated_customer(data: CustomerCreate | Mapping[str, object]) -> CustomerCreate:
    try:
        customer_data = data if isinstance(data, CustomerCreate) else CustomerCreate.model_validate(data)
    except ValidationError as exc:
        raise CustomerValidationError(str(exc)) from exc

    phone = customer_data.phone.strip() if customer_data.phone else None
    return customer_data.model_copy(update={"phone": phone or None})


def _check_duplicate_phone(
    session: Session, phone: str | None, *, exclude_customer_id: int | None = None
) -> None:
    if not phone:
        return

    statement = select(Customer.id).where(
        func.lower(func.trim(Customer.phone)) == phone.casefold()
    )
    if exclude_customer_id is not None:
        statement = statement.where(Customer.id != exclude_customer_id)
    try:
        duplicate_exists = session.scalar(statement.limit(1)) is not None
    except SQLAlchemyError as exc:
        logger.exception("Could not check for duplicate customer phone numbers")
        raise CustomerServiceError(
            "Unable to validate the phone number because of a database error."
        ) from exc
    if duplicate_exists:
        raise DuplicateCustomerError(
            "A customer with this phone number already exists."
        )


def _commit(session: Session, action: str) -> None:
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        logger.exception("Could not %s customer", action)
        raise CustomerServiceError(
            f"Unable to {action} customer because of a database error."
        ) from exc


def _audit_customer_mutation(
    session: Session,
    *,
    customer_id: int,
    event_type: str,
    action: str,
    actor: ActorPrincipal,
    details: Mapping[str, object] | None = None,
) -> None:
    add_audit_event(
        session,
        event_type=event_type,
        entity_type="customer",
        entity_id=customer_id,
        action=action,
        result="success",
        actor_id=actor.actor_id,
        actor_role=actor.role.value,
        details=details,
    )


def create_customer(
    session: Session,
    data: CustomerCreate | Mapping[str, object],
    *,
    actor: ActorPrincipal | None = None,
) -> Customer:
    """Validate and save a customer, rejecting duplicate phone numbers."""
    acting_owner = require_owner(actor)
    customer_data = _validated_customer(data)
    _check_duplicate_phone(session, customer_data.phone)

    customer = Customer(**customer_data.model_dump())
    session.add(customer)
    try:
        session.flush()
    except SQLAlchemyError as exc:
        session.rollback()
        logger.error(
            "Could not create customer (error=%s)",
            type(exc).__name__,
        )
        raise CustomerServiceError(
            "Unable to create customer because of a database error."
        ) from exc
    _audit_customer_mutation(
        session,
        customer_id=customer.id,
        event_type="customer_created",
        action="create_customer",
        actor=acting_owner,
    )
    _commit(session, "create")
    return customer


def get_all_customers(
    session: Session, *, actor: ActorPrincipal | None = None
) -> list[Customer]:
    """Return all customers ordered by name."""
    require_owner(actor)
    try:
        return list(session.scalars(select(Customer).order_by(Customer.name)).all())
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve customers")
        raise CustomerServiceError(
            "Unable to retrieve customers because of a database error."
        ) from exc


def get_customer_by_id(
    session: Session,
    customer_id: int,
    *,
    actor: ActorPrincipal | None = None,
) -> Customer | None:
    """Return a customer by ID, or None if no such customer exists."""
    require_customer_access(actor, customer_id)
    try:
        return session.get(Customer, customer_id)
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve customer %s", customer_id)
        raise CustomerServiceError(
            "Unable to retrieve the customer because of a database error."
        ) from exc


def update_customer(
    session: Session,
    customer_id: int,
    data: CustomerCreate | Mapping[str, object],
    *,
    actor: ActorPrincipal | None = None,
) -> Customer:
    """Replace a customer's editable details after validating the new values."""
    acting_owner = require_owner(actor)
    customer = get_customer_by_id(session, customer_id, actor=actor)
    if customer is None:
        raise CustomerNotFoundError("Customer not found.")

    customer_data = _validated_customer(data)
    _check_duplicate_phone(
        session, customer_data.phone, exclude_customer_id=customer_id
    )
    changed_fields = []
    for field, value in customer_data.model_dump().items():
        if getattr(customer, field) != value:
            changed_fields.append(field)
        setattr(customer, field, value)

    _audit_customer_mutation(
        session,
        customer_id=customer.id,
        event_type="customer_updated",
        action="update_customer",
        actor=acting_owner,
        details={"changed_fields": changed_fields},
    )
    _commit(session, "update")
    return customer


def search_customers(
    session: Session, query: str, *, actor: ActorPrincipal | None = None
) -> list[Customer]:
    """Search customer names and phone numbers; blank queries return all."""
    require_owner(actor)
    search_term = query.strip()
    if not search_term:
        return get_all_customers(session, actor=actor)

    pattern = f"%{search_term}%"
    statement = (
        select(Customer)
        .where(
            Customer.name.ilike(pattern)
            | Customer.phone.ilike(pattern)
        )
        .order_by(Customer.name)
    )
    try:
        return list(session.scalars(statement).all())
    except SQLAlchemyError as exc:
        logger.exception("Could not search customers")
        raise CustomerServiceError(
            "Unable to search customers because of a database error."
        ) from exc


def delete_customer(
    session: Session,
    customer_id: int,
    *,
    actor: ActorPrincipal | None = None,
) -> None:
    """Delete an unreferenced customer; retain customers linked to records."""
    acting_owner = require_owner(actor)
    customer = get_customer_by_id(session, customer_id, actor=actor)
    if customer is None:
        raise CustomerNotFoundError("Customer not found.")

    try:
        has_orders = session.scalar(
            select(Order.id).where(Order.customer_id == customer_id).limit(1)
        )
        has_conversations = session.scalar(
            select(Conversation.id)
            .where(Conversation.customer_id == customer_id)
            .limit(1)
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not check records linked to customer %s", customer_id)
        raise CustomerServiceError(
            "Unable to verify whether this customer can be deleted."
        ) from exc
    if has_orders is not None or has_conversations is not None:
        raise CustomerInUseError(
            "This customer cannot be deleted because orders or conversations are linked."
        )

    session.delete(customer)
    _audit_customer_mutation(
        session,
        customer_id=customer.id,
        event_type="customer_deleted",
        action="delete_customer",
        actor=acting_owner,
    )
    _commit(session, "delete")
