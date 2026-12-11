"""Database operations for product management."""

import logging
from collections.abc import Mapping

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.models import Product
from backend.schemas import ProductCreate
from backend.services.audit_service import add_audit_event
from backend.services.authorization_service import (
    ActionCategory,
    ActorPrincipal,
    agent_principal,
    require_action,
)

logger = logging.getLogger(__name__)


class ProductServiceError(RuntimeError):
    """Base error for product service operations."""


class ProductValidationError(ProductServiceError):
    """Raised when product input is invalid."""


class ProductNotFoundError(ProductServiceError):
    """Raised when a requested product does not exist."""


class DuplicateActiveProductError(ProductServiceError):
    """Raised when another active product has the same name."""


def _validated_product(data: ProductCreate | Mapping[str, object]) -> ProductCreate:
    try:
        product_data = data if isinstance(data, ProductCreate) else ProductCreate.model_validate(data)
    except ValidationError as exc:
        raise ProductValidationError(str(exc)) from exc

    return product_data.model_copy(
        update={
            "name": product_data.name.strip(),
            "unit": product_data.unit.strip(),
        }
    )


def _check_duplicate_active_name(
    session: Session, name: str, *, exclude_product_id: int | None = None
) -> None:
    statement = select(Product.id).where(
        Product.is_active.is_(True),
        func.lower(func.trim(Product.name)) == name.casefold(),
    )
    if exclude_product_id is not None:
        statement = statement.where(Product.id != exclude_product_id)
    try:
        duplicate_exists = session.scalar(statement.limit(1)) is not None
    except SQLAlchemyError as exc:
        logger.exception("Could not check for duplicate active product names")
        raise ProductServiceError(
            "Unable to validate the product name because of a database error."
        ) from exc
    if duplicate_exists:
        raise DuplicateActiveProductError(
            "An active product with this name already exists."
        )


def _commit(session: Session, action: str) -> None:
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        logger.exception("Could not %s product", action)
        raise ProductServiceError(
            f"Unable to {action} product because of a database error."
        ) from exc


def create_product(
    session: Session,
    data: ProductCreate | Mapping[str, object],
    *,
    actor: ActorPrincipal | None = None,
) -> Product:
    """Validate and save a product; setting its initial price is owner-only."""
    product_data = _validated_product(data)
    acting_principal = actor or agent_principal()
    require_action(
        session,
        acting_principal,
        ActionCategory.PRICE_MODIFICATION,
    )
    if product_data.is_active:
        _check_duplicate_active_name(session, product_data.name)

    product = Product(**product_data.model_dump())
    session.add(product)
    add_audit_event(
        session,
        event_type="product_created",
        entity_type="product",
        entity_id=product_data.name,
        action="create_product",
        result="success",
        actor_id=acting_principal.actor_id,
        actor_role=acting_principal.role.value,
        approval_status=(
            "approved" if acting_principal.role.value == "owner" else None
        ),
        approver_id=(
            acting_principal.actor_id
            if acting_principal.role.value == "owner"
            else None
        ),
        details={
            "product_name": product_data.name,
            "price": str(product_data.price),
            "unit": product_data.unit,
        },
    )
    _commit(session, "create")
    return product


def get_all_products(session: Session) -> list[Product]:
    """Return active and inactive products for management screens."""
    try:
        return list(
            session.scalars(
                select(Product).order_by(Product.is_active.desc(), Product.name)
            ).all()
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve products")
        raise ProductServiceError(
            "Unable to retrieve products because of a database error."
        ) from exc


def get_active_products(session: Session) -> list[Product]:
    """Return only products currently available for new orders."""
    try:
        return list(
            session.scalars(
                select(Product)
                .where(Product.is_active.is_(True))
                .order_by(Product.name)
            ).all()
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve active products")
        raise ProductServiceError(
            "Unable to retrieve active products because of a database error."
        ) from exc


def get_product_by_id(session: Session, product_id: int) -> Product | None:
    """Return a product by ID, including inactive products."""
    try:
        return session.get(Product, product_id)
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve product %s", product_id)
        raise ProductServiceError(
            "Unable to retrieve the product because of a database error."
        ) from exc


def update_product(
    session: Session,
    product_id: int,
    data: ProductCreate | Mapping[str, object],
    *,
    actor: ActorPrincipal | None = None,
) -> Product:
    """Update product details and price after validating active-name conflicts."""
    product = get_product_by_id(session, product_id)
    if product is None:
        raise ProductNotFoundError("Product not found.")

    product_data = _validated_product(data)
    acting_principal = actor or agent_principal()
    price_changed = product.price != product_data.price
    if price_changed:
        require_action(
            session,
            acting_principal,
            ActionCategory.PRICE_MODIFICATION,
        )
    if product_data.is_active:
        _check_duplicate_active_name(
            session, product_data.name, exclude_product_id=product_id
        )
    for field, value in product_data.model_dump().items():
        setattr(product, field, value)

    add_audit_event(
        session,
        event_type="product_updated",
        entity_type="product",
        entity_id=product.id,
        action="update_product",
        result="success",
        actor_id=acting_principal.actor_id,
        actor_role=acting_principal.role.value,
        approval_status=(
            "approved"
            if price_changed and acting_principal.role.value == "owner"
            else None
        ),
        approver_id=(
            acting_principal.actor_id
            if price_changed and acting_principal.role.value == "owner"
            else None
        ),
        details={
            "product_name": product.name,
            "price_changed": price_changed,
            "price": str(product.price),
        },
    )
    _commit(session, "update")
    return product


def search_products(session: Session, query: str) -> list[Product]:
    """Search active and inactive products by name."""
    search_term = query.strip()
    statement = select(Product)
    if search_term:
        statement = statement.where(Product.name.ilike(f"%{search_term}%"))
    statement = statement.order_by(Product.is_active.desc(), Product.name)

    try:
        return list(session.scalars(statement).all())
    except SQLAlchemyError as exc:
        logger.exception("Could not search products")
        raise ProductServiceError(
            "Unable to search products because of a database error."
        ) from exc


def set_product_active(
    session: Session,
    product_id: int,
    is_active: bool,
    *,
    actor: ActorPrincipal | None = None,
) -> Product:
    """Activate or deactivate a product without deleting its order history."""
    product = get_product_by_id(session, product_id)
    if product is None:
        raise ProductNotFoundError("Product not found.")

    if is_active:
        _check_duplicate_active_name(
            session, product.name, exclude_product_id=product_id
        )
    product.is_active = is_active
    acting_principal = actor or agent_principal()
    add_audit_event(
        session,
        event_type="product_availability_updated",
        entity_type="product",
        entity_id=product.id,
        action="activate_product" if is_active else "deactivate_product",
        result="success",
        actor_id=acting_principal.actor_id,
        actor_role=acting_principal.role.value,
        details={"is_active": is_active},
    )
    _commit(session, "update")
    return product


def deactivate_product(
    session: Session,
    product_id: int,
    *,
    actor: ActorPrincipal | None = None,
) -> Product:
    """Mark a product inactive; keep it and any linked order history."""
    return set_product_active(session, product_id, False, actor=actor)


def activate_product(
    session: Session,
    product_id: int,
    *,
    actor: ActorPrincipal | None = None,
) -> Product:
    """Reactivate a product if its name is not already active."""
    return set_product_active(session, product_id, True, actor=actor)
