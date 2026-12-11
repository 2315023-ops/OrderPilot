"""Database operations and business rules for order management."""

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, joinedload, selectinload

from automation.time_utils import (
    as_business_datetime,
    business_timezone,
    local_day_bounds,
)
from backend.models import Customer, Order, Payment, Product
from backend.schemas import OrderCreate, OrderUpdate, PaymentCreate
from backend.services.audit_service import add_audit_event
from backend.services.authorization_service import (
    ActionCategory,
    ActorPrincipal,
    ActorRole,
    AuthorizationError,
    get_safety_settings,
    is_authenticated_owner,
    require_customer_access,
    require_owner,
    require_action,
)

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
ORDER_STATUSES = (
    "new",
    "awaiting_details",
    "awaiting_approval",
    "confirmed",
    "in_preparation",
    "ready",
    "delivered",
    "cancelled",
)
STATUS_TRANSITIONS = {
    "new": {"awaiting_details", "awaiting_approval", "confirmed", "cancelled"},
    "awaiting_details": {"awaiting_approval", "confirmed", "cancelled"},
    "awaiting_approval": {"confirmed", "cancelled"},
    "confirmed": {"in_preparation", "cancelled"},
    "in_preparation": {"ready", "cancelled"},
    "ready": {"delivered", "cancelled"},
    "delivered": set(),
    "cancelled": set(),
}


class OrderServiceError(RuntimeError):
    """Base error for order service operations."""


class OrderValidationError(OrderServiceError):
    """Raised when an order or payment violates business rules."""


class OrderNotFoundError(OrderServiceError):
    """Raised when a requested order does not exist."""


class InvalidOrderTransitionError(OrderValidationError):
    """Raised when an order status transition is not permitted."""


class PossibleDuplicateOrderError(OrderValidationError):
    """Raised when creation resembles a recent order and needs confirmation."""

    def __init__(self, orders: list[Order]) -> None:
        self.orders = orders
        order_numbers = ", ".join(order.order_number for order in orders)
        super().__init__(
            "A similar recent order exists "
            f"({order_numbers}). Confirm that this is a separate purchase."
        )


@dataclass(frozen=True)
class OrderAmounts:
    total_amount: Decimal
    paid_amount: Decimal
    balance_amount: Decimal
    payment_status: str


@dataclass(frozen=True)
class OrderSummary:
    total_orders: int
    today_orders: int
    tomorrow_deliveries: int
    pending_orders: int
    completed_orders: int
    cancelled_orders: int
    total_order_value: Decimal
    total_collected_amount: Decimal
    outstanding_balance: Decimal


def calculate_order_amounts(
    quantity: Decimal | int | float | str,
    unit_price: Decimal | int | float | str,
    paid_amount: Decimal | int | float | str = Decimal("0.00"),
) -> OrderAmounts:
    """Calculate currency amounts using the order's quantity and unit price."""
    try:
        quantity_value = Decimal(str(quantity))
        unit_price_value = Decimal(str(unit_price))
        paid_value = Decimal(str(paid_amount))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise OrderValidationError("Order amounts must be valid numbers.") from exc

    if not quantity_value.is_finite() or quantity_value <= 0:
        raise OrderValidationError("Quantity must be greater than zero.")
    if (
        not unit_price_value.is_finite()
        or not paid_value.is_finite()
        or unit_price_value < 0
        or paid_value < 0
    ):
        raise OrderValidationError("Money amounts cannot be negative.")

    total = (quantity_value * unit_price_value).quantize(
        CENT, rounding=ROUND_HALF_UP
    )
    if total > Decimal("9999999999.99"):
        raise OrderValidationError("The order total exceeds the supported limit.")
    paid = paid_value.quantize(CENT, rounding=ROUND_HALF_UP)
    if paid > total:
        raise OrderValidationError("Payment cannot exceed the order total.")
    balance = (total - paid).quantize(CENT)
    payment_status = (
        "pending" if paid == 0 else "paid" if balance == 0 else "partially_paid"
    )
    return OrderAmounts(total, paid, balance, payment_status)


def _validated_create(data: OrderCreate | Mapping[str, object]) -> OrderCreate:
    try:
        return data if isinstance(data, OrderCreate) else OrderCreate.model_validate(data)
    except ValidationError as exc:
        raise OrderValidationError(str(exc)) from exc


def _validated_update(data: OrderUpdate | Mapping[str, object]) -> OrderUpdate:
    try:
        return data if isinstance(data, OrderUpdate) else OrderUpdate.model_validate(data)
    except ValidationError as exc:
        raise OrderValidationError(str(exc)) from exc


def _commit(session: Session, action: str) -> None:
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        logger.exception("Could not %s order", action)
        raise OrderServiceError(
            f"Unable to {action} the order because of a database error."
        ) from exc


def _get_order(session: Session, order_id: int) -> Order:
    try:
        order = session.scalar(
            select(Order)
            .options(joinedload(Order.customer), joinedload(Order.product))
            .where(Order.id == order_id)
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve order %s", order_id)
        raise OrderServiceError(
            "Unable to retrieve the order because of a database error."
        ) from exc
    if order is None:
        raise OrderNotFoundError("Order not found.")
    return order


def _get_customer(session: Session, customer_id: int) -> Customer:
    try:
        customer = session.get(Customer, customer_id)
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve customer %s for order", customer_id)
        raise OrderServiceError(
            "Unable to validate the customer because of a database error."
        ) from exc
    if customer is None:
        raise OrderValidationError("The selected customer does not exist.")
    return customer


def _get_product(
    session: Session, product_id: int, *, require_active: bool
) -> Product:
    try:
        product = session.get(Product, product_id)
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve product %s for order", product_id)
        raise OrderServiceError(
            "Unable to validate the product because of a database error."
        ) from exc
    if product is None:
        raise OrderValidationError("The selected product does not exist.")
    if require_active and not product.is_active:
        raise OrderValidationError("Only active products can be ordered.")
    return product


def _require_order_read_access(
    actor: ActorPrincipal | None,
    customer_id: int,
    *,
    allow_agent: bool = False,
) -> None:
    if is_authenticated_owner(actor):
        return
    if (
        actor is not None
        and actor.role == ActorRole.CUSTOMER
        and actor.actor_id == f"customer:{customer_id}"
    ):
        return
    if allow_agent and actor is not None and actor.role == ActorRole.AGENT:
        return
    raise AuthorizationError(
        "Only an authenticated owner or the verified customer can access this order."
    )


def _require_order_update_actor(actor: ActorPrincipal | None) -> ActorPrincipal:
    if actor is None:
        raise AuthorizationError("An authenticated actor is required.")
    if actor.role == ActorRole.AGENT:
        return actor
    return require_owner(actor)


def generate_order_number(
    session: Session, *, now: datetime | None = None
) -> str:
    """Generate the next readable order number for the current year."""
    year = (now or datetime.now(timezone.utc)).year
    prefix = f"ORD-{year}-"
    try:
        existing_numbers = session.scalars(
            select(Order.order_number).where(
                Order.order_number.like(f"{prefix}%")
            )
        ).all()
    except SQLAlchemyError as exc:
        logger.exception("Could not generate an order number")
        raise OrderServiceError(
            "Unable to generate an order number because of a database error."
        ) from exc

    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    sequence = max(
        (
            int(match.group(1))
            for value in existing_numbers
            if (match := pattern.match(value))
        ),
        default=0,
    )
    return f"{prefix}{sequence + 1:04d}"


def find_possible_duplicate_orders(
    session: Session,
    *,
    customer_id: int,
    product_id: int,
    quantity: Decimal,
    delivery_date: date | None,
    actor: ActorPrincipal | None = None,
    now: datetime | None = None,
    exclude_order_id: int | None = None,
    window_minutes: int = 5,
) -> list[Order]:
    """Find matching, non-cancelled orders created within a short window."""
    _require_order_read_access(actor, customer_id, allow_agent=True)
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(
        minutes=window_minutes
    )
    statement = select(Order).where(
        Order.customer_id == customer_id,
        Order.product_id == product_id,
        Order.quantity == quantity,
        Order.delivery_date == delivery_date,
        Order.order_status != "cancelled",
        Order.created_at >= cutoff,
    )
    if exclude_order_id is not None:
        statement = statement.where(Order.id != exclude_order_id)
    try:
        return list(
            session.scalars(statement.order_by(Order.created_at.desc())).all()
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not check for possible duplicate orders")
        raise OrderServiceError(
            "Unable to check for duplicate orders because of a database error."
        ) from exc


def create_order(
    session: Session,
    data: OrderCreate | Mapping[str, object],
    *,
    actor: ActorPrincipal | None = None,
    verified_advance: bool = False,
    payment_method: str = "cash",
    payment_reference: str | None = None,
    allow_possible_duplicate: bool = False,
) -> Order:
    """Create an order with product-derived pricing and optional verified advance."""
    acting_principal = _require_order_update_actor(actor)
    order_data = _validated_create(data)
    customer = _get_customer(session, order_data.customer_id)
    product = _get_product(session, order_data.product_id, require_active=True)

    if order_data.advance_amount > 0 and not verified_advance:
        raise OrderValidationError(
            "Confirm that the advance has been received before recording it."
        )
    if order_data.paid_amount not in (None, Decimal("0.00")):
        if not verified_advance or order_data.paid_amount != order_data.advance_amount:
            raise OrderValidationError(
                "Paid amounts must be recorded as verified payments."
            )
    if order_data.unit_price is not None and order_data.unit_price != product.price:
        raise OrderValidationError(
            "The order unit price is taken from the selected product."
        )

    amounts = calculate_order_amounts(
        order_data.quantity, product.price, order_data.advance_amount
    )
    settings = get_safety_settings(session)
    action = (
        ActionCategory.HIGH_VALUE_ORDER_CREATION
        if amounts.total_amount >= settings.high_value_order_threshold
        else ActionCategory.NORMAL_ORDER_CREATION
    )
    require_action(
        session,
        acting_principal,
        action,
        amount=amounts.total_amount,
    )
    if order_data.advance_amount > 0 or (
        order_data.paid_amount not in (None, Decimal("0.00"))
    ):
        require_action(
            session,
            acting_principal,
            ActionCategory.PAYMENT_CONFIRMATION,
            manual_payment_verified=verified_advance,
        )
    if (
        order_data.total_amount is not None
        and order_data.total_amount != amounts.total_amount
    ):
        raise OrderValidationError(
            "The order total must match quantity multiplied by the product price."
        )
    if order_data.advance_amount > 0 and not payment_method.strip():
        raise OrderValidationError("A payment method is required for an advance.")
    if allow_possible_duplicate:
        require_owner(actor or agent_principal())

    possible_duplicates = find_possible_duplicate_orders(
        session,
        customer_id=customer.id,
        product_id=product.id,
        quantity=order_data.quantity,
        delivery_date=order_data.delivery_date,
        actor=acting_principal,
    )
    if possible_duplicates and not allow_possible_duplicate:
        raise PossibleDuplicateOrderError(possible_duplicates)

    order = Order(
        order_number=generate_order_number(session),
        customer_id=customer.id,
        product_id=product.id,
        quantity=order_data.quantity,
        unit=product.unit,
        delivery_date=order_data.delivery_date,
        delivery_time=order_data.delivery_time,
        delivery_address=order_data.delivery_address or customer.address,
        unit_price=product.price,
        total_amount=amounts.total_amount,
        advance_amount=order_data.advance_amount,
        paid_amount=amounts.paid_amount,
        balance_amount=amounts.balance_amount,
        payment_status=amounts.payment_status,
        order_status="new",
        notes=order_data.notes,
    )
    session.add(order)
    if order_data.advance_amount > 0:
        try:
            session.flush()
            payment_data = PaymentCreate(
                order_id=order.id,
                amount=order_data.advance_amount,
                payment_method=payment_method,
                payment_reference=payment_reference,
                payment_status="completed",
            )
        except ValidationError as exc:
            session.rollback()
            raise OrderValidationError(str(exc)) from exc
        except SQLAlchemyError as exc:
            session.rollback()
            logger.exception("Could not save an order with a verified advance")
            raise OrderServiceError(
                "Unable to save the order because of a database error."
            ) from exc
        session.add(Payment(**payment_data.model_dump()))

    add_audit_event(
        session,
        event_type="order_created",
        entity_type="order",
        entity_id=order.order_number,
        action="create_order",
        result="success",
        actor_id=acting_principal.actor_id,
        actor_role=acting_principal.role.value,
        details={
            "customer_id": customer.id,
            "product_id": product.id,
            "quantity": str(order.quantity),
            "total_amount": str(order.total_amount),
            "payment_recorded": order_data.advance_amount > 0,
        },
    )
    _commit(session, "create")
    return order


def get_all_orders(
    session: Session, *, actor: ActorPrincipal | None = None
) -> list[Order]:
    """Return all orders, newest first, with their customer and product loaded."""
    require_owner(actor)
    try:
        return list(
            session.scalars(
                select(Order)
                .options(joinedload(Order.customer), joinedload(Order.product))
                .order_by(Order.created_at.desc(), Order.id.desc())
            ).all()
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve orders")
        raise OrderServiceError(
            "Unable to retrieve orders because of a database error."
        ) from exc


def get_orders_for_customer(
    session: Session,
    customer_id: int,
    *,
    actor: ActorPrincipal | None = None,
) -> list[Order]:
    """Return orders scoped to one verified customer, with payment records loaded."""
    if customer_id <= 0:
        raise OrderValidationError("A valid customer is required.")
    require_customer_access(actor, customer_id)
    try:
        return list(
            session.scalars(
                select(Order)
                .options(
                    joinedload(Order.customer),
                    joinedload(Order.product),
                    selectinload(Order.payments),
                )
                .where(Order.customer_id == customer_id)
                .order_by(Order.created_at.desc(), Order.id.desc())
            ).all()
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve orders for verified customer")
        raise OrderServiceError(
            "Unable to retrieve orders for the verified customer."
        ) from exc


def get_order_by_id(
    session: Session,
    order_id: int,
    *,
    actor: ActorPrincipal | None = None,
) -> Order | None:
    """Return an order by database ID."""
    if actor is None:
        raise AuthorizationError("An authenticated actor is required.")
    try:
        order = session.scalar(
            select(Order)
            .options(joinedload(Order.customer), joinedload(Order.product))
            .where(Order.id == order_id)
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve order %s", order_id)
        raise OrderServiceError(
            "Unable to retrieve the order because of a database error."
        ) from exc
    if order is not None:
        _require_order_read_access(actor, order.customer_id, allow_agent=True)
    return order


def get_order_by_number(
    session: Session,
    order_number: str,
    *,
    actor: ActorPrincipal | None = None,
) -> Order | None:
    """Return an order by its unique readable number."""
    if actor is None:
        raise AuthorizationError("An authenticated actor is required.")
    try:
        order = session.scalar(
            select(Order)
            .options(joinedload(Order.customer), joinedload(Order.product))
            .where(Order.order_number == order_number.strip())
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve order %s", order_number)
        raise OrderServiceError(
            "Unable to retrieve the order because of a database error."
        ) from exc
    if order is not None:
        _require_order_read_access(
            actor, order.customer_id, allow_agent=True
        )
    return order


def search_orders(
    session: Session,
    query: str,
    *,
    actor: ActorPrincipal | None = None,
) -> list[Order]:
    """Search order number and customer name."""
    require_owner(actor)
    search_term = query.strip()
    statement = (
        select(Order)
        .join(Order.customer)
        .options(joinedload(Order.customer), joinedload(Order.product))
    )
    if search_term:
        pattern = f"%{search_term}%"
        statement = statement.where(
            Order.order_number.ilike(pattern) | Customer.name.ilike(pattern)
        )
    statement = statement.order_by(Order.created_at.desc(), Order.id.desc())
    try:
        return list(session.scalars(statement).all())
    except SQLAlchemyError as exc:
        logger.exception("Could not search orders")
        raise OrderServiceError(
            "Unable to search orders because of a database error."
        ) from exc


def filter_orders(
    session: Session,
    *,
    status: str | None = None,
    delivery_date: date | None = None,
    actor: ActorPrincipal | None = None,
) -> list[Order]:
    """Filter orders by status and/or delivery date."""
    require_owner(actor)
    normalized_status = status.strip().lower() if status else None
    if normalized_status and normalized_status not in ORDER_STATUSES:
        raise OrderValidationError("Invalid order status filter.")
    statement = select(Order).options(
        joinedload(Order.customer), joinedload(Order.product)
    )
    if normalized_status:
        statement = statement.where(Order.order_status == normalized_status)
    if delivery_date is not None:
        statement = statement.where(Order.delivery_date == delivery_date)
    try:
        return list(
            session.scalars(
                statement.order_by(Order.delivery_date, Order.created_at.desc())
            ).all()
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not filter orders")
        raise OrderServiceError(
            "Unable to filter orders because of a database error."
        ) from exc


def update_order(
    session: Session,
    order_id: int,
    data: OrderUpdate | Mapping[str, object],
    *,
    actor: ActorPrincipal | None = None,
    allow_possible_duplicate: bool = False,
) -> Order:
    """Update order details while retaining the agreed unit price."""
    acting_principal = _require_order_update_actor(actor)
    order_data = _validated_update(data)
    order = _get_order(session, order_id)
    if order.order_status in ("delivered", "cancelled"):
        raise OrderValidationError(
            "Delivered or cancelled orders can no longer be edited."
        )
    if allow_possible_duplicate:
        require_owner(acting_principal)
    fields = order_data.model_fields_set

    customer = (
        _get_customer(session, order_data.customer_id)
        if "customer_id" in fields and order_data.customer_id is not None
        else order.customer
    )
    product_changed = (
        "product_id" in fields
        and order_data.product_id is not None
        and order_data.product_id != order.product_id
    )
    product = (
        _get_product(
            session, order_data.product_id, require_active=True
        )
        if product_changed
        else order.product
    )
    quantity = (
        order_data.quantity
        if "quantity" in fields and order_data.quantity is not None
        else order.quantity
    )
    unit_price = product.price if product_changed else order.unit_price
    amounts = calculate_order_amounts(quantity, unit_price, order.paid_amount)
    if amounts.paid_amount != order.paid_amount:
        raise OrderValidationError("Existing payment amounts cannot be changed here.")
    if (
        amounts.total_amount != order.total_amount
        and amounts.total_amount
        >= get_safety_settings(session).high_value_order_threshold
    ):
        require_action(
            session,
            acting_principal,
            ActionCategory.HIGH_VALUE_ORDER_CREATION,
            amount=amounts.total_amount,
        )

    delivery_date = (
        order_data.delivery_date
        if "delivery_date" in fields
        else order.delivery_date
    )
    relevant_fields_changed = (
        customer.id != order.customer_id
        or product.id != order.product_id
        or quantity != order.quantity
        or delivery_date != order.delivery_date
    )
    if relevant_fields_changed:
        possible_duplicates = find_possible_duplicate_orders(
            session,
            customer_id=customer.id,
            product_id=product.id,
            quantity=quantity,
            delivery_date=delivery_date,
            actor=acting_principal,
            exclude_order_id=order.id,
        )
        if possible_duplicates and not allow_possible_duplicate:
            raise PossibleDuplicateOrderError(possible_duplicates)

    order.customer = customer
    order.product = product
    order.customer_id = customer.id
    order.product_id = product.id
    order.quantity = quantity
    order.unit = product.unit if product_changed else order.unit
    order.unit_price = unit_price
    order.total_amount = amounts.total_amount
    order.balance_amount = amounts.balance_amount
    order.payment_status = amounts.payment_status
    if "delivery_date" in fields:
        order.delivery_date = order_data.delivery_date
    if "delivery_time" in fields:
        order.delivery_time = order_data.delivery_time
    if "delivery_address" in fields:
        order.delivery_address = order_data.delivery_address
    elif "customer_id" in fields and order.delivery_address is None:
        order.delivery_address = customer.address
    if "notes" in fields:
        order.notes = order_data.notes

    add_audit_event(
        session,
        event_type="order_updated",
        entity_type="order",
        entity_id=order.order_number,
        action="update_order",
        result="success",
        actor_id=acting_principal.actor_id,
        actor_role=acting_principal.role.value,
        details={
            "changed_fields": sorted(fields),
            "total_amount": str(order.total_amount),
        },
    )
    _commit(session, "update")
    return order


def update_order_status(
    session: Session,
    order_id: int,
    new_status: str,
    *,
    actor: ActorPrincipal | None = None,
) -> Order:
    """Move an order only along an explicitly allowed status transition."""
    acting_principal = require_owner(actor)
    status = new_status.strip().lower()
    if status not in ORDER_STATUSES:
        raise OrderValidationError("Invalid order status.")
    if status == "cancelled":
        raise OrderValidationError(
            "Cancellation requires owner approval through the approval workflow."
        )
    order = _get_order(session, order_id)
    if status == order.order_status:
        return order
    if status not in STATUS_TRANSITIONS.get(order.order_status, set()):
        raise InvalidOrderTransitionError(
            f"Cannot move an order from {order.order_status} to {status}."
        )
    order.order_status = status
    add_audit_event(
        session,
        event_type="order_status_updated",
        entity_type="order",
        entity_id=order.order_number,
        action="update_order_status",
        result="success",
        actor_id=acting_principal.actor_id,
        actor_role=acting_principal.role.value,
        details={"new_status": status},
    )
    _commit(session, "update")
    return order


def record_payment(
    session: Session,
    order_id: int,
    amount: Decimal | int | float | str,
    *,
    payment_method: str,
    payment_reference: str | None = None,
    verified: bool,
    actor: ActorPrincipal | None = None,
) -> Order:
    """Record a verified payment and update paid and outstanding amounts."""
    acting_principal = require_owner(actor)
    if not verified:
        raise OrderValidationError(
            "A payment must be confirmed as received before it is recorded."
        )
    require_action(
        session,
        acting_principal,
        ActionCategory.PAYMENT_CONFIRMATION,
        manual_payment_verified=verified,
    )
    order = _get_order(session, order_id)
    if order.order_status == "cancelled":
        raise OrderValidationError("Payments cannot be recorded on a cancelled order.")
    try:
        payment_data = PaymentCreate(
            order_id=order.id,
            amount=amount,
            payment_method=payment_method,
            payment_reference=payment_reference,
            payment_status="completed",
        )
    except ValidationError as exc:
        raise OrderValidationError(str(exc)) from exc
    if payment_data.amount <= 0:
        raise OrderValidationError("Payment amount must be greater than zero.")

    amounts = calculate_order_amounts(
        order.quantity,
        order.unit_price,
        order.paid_amount + payment_data.amount,
    )
    order.paid_amount = amounts.paid_amount
    order.balance_amount = amounts.balance_amount
    order.payment_status = amounts.payment_status
    session.add(Payment(**payment_data.model_dump()))
    add_audit_event(
        session,
        event_type="payment_recorded",
        entity_type="order",
        entity_id=order.order_number,
        action="record_payment",
        result="success",
        actor_id=acting_principal.actor_id,
        actor_role=acting_principal.role.value,
        details={
            "amount": str(payment_data.amount),
            "payment_method": payment_data.payment_method,
        },
    )
    _commit(session, "record payment for")
    return order


def update_order_payment(
    session: Session,
    order_id: int,
    amount: Decimal | int | float | str,
    *,
    payment_method: str,
    payment_reference: str | None = None,
    verified: bool,
    actor: ActorPrincipal | None = None,
) -> Order:
    """Backward-compatible descriptive alias for recording an order payment."""
    return record_payment(
        session,
        order_id,
        amount,
        payment_method=payment_method,
        payment_reference=payment_reference,
        verified=verified,
        actor=actor,
    )


def cancel_order(
    session: Session,
    order_id: int,
    reason: str,
    *,
    actor: ActorPrincipal | None = None,
) -> Order:
    """Cancel an undelivered order and retain the supplied reason."""
    acting_principal = require_owner(actor)
    require_action(
        session,
        acting_principal,
        ActionCategory.ORDER_CANCELLATION,
    )
    cancellation_reason = reason.strip()
    if not cancellation_reason:
        raise OrderValidationError("A cancellation reason is required.")
    order = _get_order(session, order_id)
    if "cancelled" not in STATUS_TRANSITIONS.get(order.order_status, set()):
        raise InvalidOrderTransitionError(
            f"An order in {order.order_status} status cannot be cancelled."
        )
    order.order_status = "cancelled"
    order.cancellation_reason = cancellation_reason
    add_audit_event(
        session,
        event_type="order_cancelled",
        entity_type="order",
        entity_id=order.order_number,
        action="cancel_order",
        result="success",
        actor_id=acting_principal.actor_id,
        actor_role=acting_principal.role.value,
        approval_status="approved",
        approver_id=acting_principal.actor_id,
        details={"reason_provided": True},
    )
    _commit(session, "cancel")
    return order


def get_order_summary(
    session: Session,
    *,
    actor: ActorPrincipal | None = None,
    today: date | None = None,
) -> OrderSummary:
    """Calculate dashboard statistics directly from persisted order records."""
    require_owner(actor)
    timezone_value = business_timezone()
    summary_date = today or as_business_datetime(None, timezone_value).date()
    tomorrow = summary_date + timedelta(days=1)
    today_start, today_end = local_day_bounds(summary_date, timezone_value)
    try:
        total_orders = session.scalar(select(func.count(Order.id))) or 0
        today_orders = (
            session.scalar(
                select(func.count(Order.id)).where(
                    Order.created_at >= today_start,
                    Order.created_at < today_end,
                )
            )
            or 0
        )
        tomorrow_deliveries = (
            session.scalar(
                select(func.count(Order.id)).where(
                    Order.delivery_date == tomorrow,
                    Order.order_status.not_in(("delivered", "cancelled")),
                )
            )
            or 0
        )
        pending_orders = (
            session.scalar(
                select(func.count(Order.id)).where(
                    Order.order_status.not_in(("delivered", "cancelled"))
                )
            )
            or 0
        )
        completed_orders = (
            session.scalar(
                select(func.count(Order.id)).where(Order.order_status == "delivered")
            )
            or 0
        )
        cancelled_orders = (
            session.scalar(
                select(func.count(Order.id)).where(Order.order_status == "cancelled")
            )
            or 0
        )
        total_order_value = session.scalar(
            select(func.coalesce(func.sum(Order.total_amount), 0)).where(
                Order.order_status != "cancelled"
            )
        )
        total_collected_amount = session.scalar(
            select(func.coalesce(func.sum(Order.paid_amount), 0))
        )
        outstanding_balance = session.scalar(
            select(func.coalesce(func.sum(Order.balance_amount), 0)).where(
                Order.order_status != "cancelled",
                Order.payment_status != "refunded",
                Order.balance_amount > 0,
            )
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not calculate order dashboard statistics")
        raise OrderServiceError(
            "Unable to calculate order statistics because of a database error."
        ) from exc

    to_money = lambda value: Decimal(str(value or 0)).quantize(CENT)
    return OrderSummary(
        total_orders=int(total_orders),
        today_orders=int(today_orders),
        tomorrow_deliveries=int(tomorrow_deliveries),
        pending_orders=int(pending_orders),
        completed_orders=int(completed_orders),
        cancelled_orders=int(cancelled_orders),
        total_order_value=to_money(total_order_value),
        total_collected_amount=to_money(total_collected_amount),
        outstanding_balance=to_money(outstanding_balance),
    )
