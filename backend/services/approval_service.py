"""Owner-only, idempotent approval requests with revalidation before execution."""

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from backend.models import Approval, Customer, Product
from backend.schemas import OrderCreate, OrderUpdate, ProductCreate
from backend.services.audit_service import add_audit_event
from backend.services.authorization_service import (
    ActionCategory,
    ActorPrincipal,
    ActorRole,
    AuthorizationError,
    SafetyConfigurationError,
    require_owner,
    update_safety_settings,
)
from backend.services.order_service import (
    OrderServiceError,
    calculate_order_amounts,
    cancel_order,
    create_order,
    get_order_by_id,
    record_payment,
    update_order,
)
from backend.services.product_service import (
    ProductServiceError,
    create_product,
    get_product_by_id,
    update_product,
)
from agent.safety import redact_sensitive_text

logger = logging.getLogger(__name__)
DEFAULT_APPROVAL_TTL = timedelta(hours=24)
MAX_APPROVAL_TTL = timedelta(days=7)


class ApprovalServiceError(RuntimeError):
    """Base approval workflow error."""


class ApprovalNotFoundError(ApprovalServiceError):
    """Raised when an approval request does not exist."""


class ApprovalAlreadyProcessedError(ApprovalServiceError):
    """Raised when a decision is attempted more than once."""


class ApprovalExpiredError(ApprovalServiceError):
    """Raised when an approval request has expired."""


class InvalidApprovalRequestError(ApprovalServiceError):
    """Raised when an approval payload is invalid or no longer safe to execute."""


@dataclass(frozen=True)
class ApprovalDecision:
    approval: Approval
    success: bool
    execution_result: str
    message: str


_SUPPORTED_REQUEST_ACTIONS = {
    ActionCategory.NORMAL_ORDER_CREATION.value,
    ActionCategory.HIGH_VALUE_ORDER_CREATION.value,
    ActionCategory.PRICE_MODIFICATION.value,
    ActionCategory.ORDER_CANCELLATION.value,
    ActionCategory.PAYMENT_CONFIRMATION.value,
    ActionCategory.SENSITIVE_SETTINGS_CHANGE.value,
}


def _json_default(value: object) -> str:
    if isinstance(value, (Decimal, date, datetime, time)):
        return value.isoformat() if hasattr(value, "isoformat") else str(value)
    raise TypeError("Approval details contain an unsupported value.")


def _clean_string(value: object, max_length: int = 2000) -> str:
    return redact_sensitive_text(str(value))[:max_length]


def _normalize_order_payload(payload: Mapping[str, object]) -> dict[str, object]:
    order_data = payload.get("order")
    if not isinstance(order_data, Mapping):
        order_data = payload
    allowed = {
        "customer_id",
        "product_id",
        "quantity",
        "delivery_date",
        "delivery_time",
        "delivery_address",
        "notes",
        "order_id",
    }
    normalized = {
        key: order_data[key]
        for key in allowed
        if key in order_data
    }
    if "order_id" in payload:
        normalized["order_id"] = payload["order_id"]
    if "delivery_address" in normalized and normalized["delivery_address"] is not None:
        normalized["delivery_address"] = _clean_string(
            normalized["delivery_address"]
        )
    if "notes" in normalized and normalized["notes"] is not None:
        normalized["notes"] = _clean_string(normalized["notes"])
    for key in (
        "expected_product_price",
        "expected_total_amount",
        "expected_updated_at",
    ):
        if key in payload:
            normalized[key] = (
                payload[key].isoformat()
                if isinstance(payload[key], datetime)
                else str(payload[key])
            )
    if "operation" in payload:
        normalized["operation"] = _clean_string(payload["operation"], 32)
    return normalized


def _normalize_request_details(
    action: str, details: Mapping[str, object]
) -> dict[str, object]:
    if action in {
        ActionCategory.NORMAL_ORDER_CREATION.value,
        ActionCategory.HIGH_VALUE_ORDER_CREATION.value,
    }:
        return _normalize_order_payload(details)
    if action == ActionCategory.ORDER_CANCELLATION.value:
        return {
            key: (
                _clean_string(details[key])
                if key == "reason"
                else details[key]
            )
            for key in ("order_id", "customer_id", "reason")
            if key in details
        }
    if action == ActionCategory.PAYMENT_CONFIRMATION.value:
        return {
            key: details[key]
            for key in ("order_id", "amount", "payment_method")
            if key in details
        }
    if action == ActionCategory.PRICE_MODIFICATION.value:
        operation = _clean_string(details.get("operation", ""), 32)
        normalized: dict[str, object] = {"operation": operation}
        if "product_id" in details:
            normalized["product_id"] = details["product_id"]
        if "original_price" in details:
            normalized["original_price"] = str(details["original_price"])
        product = details.get("product")
        if isinstance(product, Mapping):
            normalized["product"] = {
                key: (
                    _clean_string(product[key])
                    if key in {"name", "description", "unit"}
                    and product[key] is not None
                    else product[key]
                )
                for key in ("name", "description", "price", "unit", "is_active")
                if key in product
            }
        return normalized
    if action == ActionCategory.SENSITIVE_SETTINGS_CHANGE.value:
        allowed_settings = {
            "high_value_order_threshold",
            "max_discount_percent",
        }
        return {
            key: str(value)
            for key, value in details.items()
            if key in allowed_settings and value is not None
        }
    raise InvalidApprovalRequestError("This action cannot be submitted for approval.")


def _validate_request_before_save(
    session: Session,
    action: str,
    details: Mapping[str, object],
    actor: ActorPrincipal,
) -> None:
    if action in {
        ActionCategory.NORMAL_ORDER_CREATION.value,
        ActionCategory.HIGH_VALUE_ORDER_CREATION.value,
    }:
        if details.get("operation") == "update":
            order_id = int(details.get("order_id", 0))
            if (
                order_id <= 0
                or get_order_by_id(session, order_id, actor=actor) is None
            ):
                raise InvalidApprovalRequestError(
                    "The order to update could not be verified."
                )
            return
        order_payload = details.get("order")
        if not isinstance(order_payload, Mapping):
            order_payload = details
        if not isinstance(order_payload, Mapping):
            raise InvalidApprovalRequestError("Order details are required.")
        try:
            order_data = OrderCreate.model_validate(
                {
                    **{
                        key: order_payload[key]
                        for key in (
                            "customer_id",
                            "product_id",
                            "quantity",
                            "delivery_date",
                            "delivery_time",
                            "delivery_address",
                            "notes",
                        )
                        if key in order_payload
                    },
                    "advance_amount": Decimal("0.00"),
                }
            )
        except ValidationError as exc:
            raise InvalidApprovalRequestError(
                "The proposed order details are invalid."
            ) from exc
        if session.get(Customer, order_data.customer_id) is None:
            raise InvalidApprovalRequestError(
                "The proposed order customer could not be verified."
            )
        product = session.get(Product, order_data.product_id)
        if product is None or not product.is_active:
            raise InvalidApprovalRequestError(
                "The proposed order product is not active."
            )
        expected_price = details.get("expected_product_price")
        if (
            expected_price is not None
            and Decimal(str(expected_price)) != product.price
        ):
            raise InvalidApprovalRequestError(
                "The product price changed before approval was requested."
            )
        expected_total = details.get("expected_total_amount")
        actual_total = calculate_order_amounts(
            order_data.quantity, product.price
        ).total_amount
        if expected_total is not None and Decimal(str(expected_total)) != actual_total:
            raise InvalidApprovalRequestError(
                "The proposed order total does not match the catalog."
            )
        return

    if action == ActionCategory.ORDER_CANCELLATION.value:
        order_id = int(details.get("order_id", 0))
        order = get_order_by_id(session, order_id, actor=actor)
        if order is None or order.order_status in ("cancelled", "delivered"):
            raise InvalidApprovalRequestError(
                "The order cannot be submitted for cancellation approval."
            )
        customer_id = details.get("customer_id")
        if customer_id is not None and int(customer_id) != order.customer_id:
            raise InvalidApprovalRequestError(
                "The cancellation request does not match the order owner."
            )
        if not str(details.get("reason", "")).strip():
            raise InvalidApprovalRequestError("A cancellation reason is required.")
        return

    if action == ActionCategory.PAYMENT_CONFIRMATION.value:
        order_id = int(details.get("order_id", 0))
        order = get_order_by_id(session, order_id, actor=actor)
        if order is None or order.order_status == "cancelled":
            raise InvalidApprovalRequestError(
                "The payment request does not refer to an active order."
            )
        try:
            amount = Decimal(str(details.get("amount", "0")))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise InvalidApprovalRequestError(
                "The payment amount is invalid."
            ) from exc
        if (
            not amount.is_finite()
            or amount <= 0
            or amount > order.balance_amount
        ):
            raise InvalidApprovalRequestError(
                "The payment amount must be positive and no greater than the balance."
            )
        method = str(details.get("payment_method", "")).strip()
        if not method or len(method) > 32:
            raise InvalidApprovalRequestError(
                "The payment method is invalid."
            )
        return

    if action == ActionCategory.PRICE_MODIFICATION.value:
        operation = details.get("operation")
        product_payload = details.get("product")
        if operation not in {"create_product", "update_product"} or not isinstance(
            product_payload, Mapping
        ):
            raise InvalidApprovalRequestError(
                "Only supported product price changes can be submitted."
            )
        try:
            ProductCreate.model_validate(product_payload)
        except ValidationError as exc:
            raise InvalidApprovalRequestError(
                "The proposed product details are invalid."
            ) from exc
        if operation == "update_product":
            product = get_product_by_id(session, int(details.get("product_id", 0)))
            if product is None:
                raise InvalidApprovalRequestError("The product could not be verified.")
            if Decimal(str(details.get("original_price", "-1"))) != product.price:
                raise InvalidApprovalRequestError(
                    "The product price changed before approval was requested."
                )


def _current_utc() -> datetime:
    return datetime.now(timezone.utc)


def _commit_approval_state(session: Session, safe_message: str) -> None:
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        logger.error("Approval state persistence failed (error=%s)", type(exc).__name__)
        raise ApprovalServiceError(safe_message) from exc


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _make_request_key(
    *,
    action: str,
    actor_id: str,
    details_json: str,
    idempotency_key: str | None,
    now: datetime,
) -> str:
    time_bucket = int(now.timestamp() // 300)
    unique_input = (
        f"{action}|{actor_id}|{details_json}|{idempotency_key or ''}|{time_bucket}"
    )
    return hashlib.sha256(unique_input.encode("utf-8")).hexdigest()


def create_approval_request(
    session: Session,
    *,
    action_type: ActionCategory | str,
    requested_by: ActorPrincipal,
    request_details: Mapping[str, object],
    reason: str,
    entity_type: str | None = None,
    entity_id: str | int | None = None,
    order_id: int | None = None,
    idempotency_key: str | None = None,
    expires_in: timedelta = DEFAULT_APPROVAL_TTL,
) -> Approval:
    """Create or return an existing equivalent request without executing it."""
    action = (
        action_type.value
        if isinstance(action_type, ActionCategory)
        else str(action_type)
    )
    if action not in _SUPPORTED_REQUEST_ACTIONS:
        raise InvalidApprovalRequestError("This action cannot be submitted for approval.")
    if requested_by.role not in (ActorRole.OWNER, ActorRole.AGENT, ActorRole.CUSTOMER):
        raise AuthorizationError("The requesting actor is not authorized.")
    if requested_by.role == ActorRole.OWNER:
        require_owner(requested_by)
    if not reason.strip():
        raise InvalidApprovalRequestError("A reason is required for approval.")
    if expires_in <= timedelta(0) or expires_in > MAX_APPROVAL_TTL:
        raise InvalidApprovalRequestError("The approval expiry is invalid.")
    if order_id is not None and order_id <= 0:
        raise InvalidApprovalRequestError("The related order is invalid.")

    normalized_details = _normalize_request_details(action, request_details)
    _validate_request_before_save(
        session, action, normalized_details, requested_by
    )
    details_json = json.dumps(
        normalized_details,
        default=_json_default,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    now = _current_utc()
    request_key = _make_request_key(
        action=action,
        actor_id=requested_by.actor_id,
        details_json=details_json,
        idempotency_key=idempotency_key,
        now=now,
    )
    try:
        existing = session.scalar(
            select(Approval).where(Approval.request_key == request_key)
        )
        if existing is None and order_id is not None:
            existing = session.scalar(
                select(Approval)
                .where(
                    Approval.action_type == action,
                    Approval.order_id == order_id,
                    Approval.approval_status == "pending",
                )
                .order_by(Approval.id.desc())
            )
        if existing is not None:
            return existing

        approval = Approval(
            order_id=order_id,
            action_type=action,
            requested_by=requested_by.actor_id,
            requested_by_role=requested_by.role.value,
            entity_type=(entity_type or ("order" if order_id else None)),
            entity_id=(
                str(entity_id)
                if entity_id is not None
                else str(order_id) if order_id is not None else None
            ),
            request_key=request_key,
            request_details=details_json,
            reason=_clean_string(reason),
            approval_status="pending",
            expires_at=now + expires_in,
        )
        session.add(approval)
        session.flush()
        add_audit_event(
            session,
            event_type="approval_requested",
            entity_type="approval",
            entity_id=approval.id,
            action=action,
            result="pending",
            actor_id=requested_by.actor_id,
            actor_role=requested_by.role.value,
            approval_status="pending",
            details={
                "request_reason_provided": bool(reason.strip()),
                "entity_type": approval.entity_type,
                "entity_id": approval.entity_id,
            },
        )
        _commit_approval_state(
            session,
            "Unable to update expired approval requests.",
        )
        return approval
    except IntegrityError:
        session.rollback()
        duplicate = session.scalar(
            select(Approval).where(Approval.request_key == request_key)
        )
        if duplicate is not None:
            return duplicate
        raise ApprovalServiceError("Unable to create the approval request.")
    except SQLAlchemyError as exc:
        session.rollback()
        logger.error("Approval request creation failed (error=%s)", type(exc).__name__)
        raise ApprovalServiceError("Unable to create the approval request.") from exc


def _require_owner(actor: ActorPrincipal) -> None:
    require_owner(actor)


def _expire_pending_approvals(session: Session) -> None:
    now = _current_utc()
    try:
        expired = list(
            session.scalars(
                select(Approval).where(
                    Approval.approval_status == "pending",
                    Approval.expires_at.is_not(None),
                    Approval.expires_at <= now,
                )
            ).all()
        )
    except SQLAlchemyError as exc:
        logger.error("Approval expiry lookup failed (error=%s)", type(exc).__name__)
        raise ApprovalServiceError(
            "Unable to check approval expiry."
        ) from exc
    if not expired:
        return
    for approval in expired:
        approval.approval_status = "cancelled"
        approval.execution_result = "expired"
        approval.execution_details = "Request expired before owner decision."
        approval.processed_at = now
        approval.updated_at = now
        add_audit_event(
            session,
            event_type="approval_expired",
            entity_type="approval",
            entity_id=approval.id,
            action=approval.action_type,
            result="expired",
            approval_status="cancelled",
            details={"request_key": approval.request_key},
        )
    _commit_approval_state(
        session,
        "Unable to persist expired approval requests.",
    )


def get_pending_approvals(
    session: Session, *, actor: ActorPrincipal
) -> list[Approval]:
    """List pending requests only for an authenticated owner."""
    _require_owner(actor)
    _expire_pending_approvals(session)
    try:
        return list(
            session.scalars(
                select(Approval)
                .where(Approval.approval_status == "pending")
                .order_by(Approval.created_at, Approval.id)
            ).all()
        )
    except SQLAlchemyError as exc:
        logger.error("Pending approval lookup failed (error=%s)", type(exc).__name__)
        raise ApprovalServiceError(
            "Unable to retrieve pending approval requests."
        ) from exc


def get_approval_history(
    session: Session, *, actor: ActorPrincipal, limit: int = 100
) -> list[Approval]:
    """List processed and pending approval records for an authenticated owner."""
    _require_owner(actor)
    try:
        return list(
            session.scalars(
                select(Approval)
                .order_by(Approval.created_at.desc(), Approval.id.desc())
                .limit(max(1, min(limit, 500)))
            ).all()
        )
    except SQLAlchemyError as exc:
        logger.error("Approval history lookup failed (error=%s)", type(exc).__name__)
        raise ApprovalServiceError(
            "Unable to retrieve approval history."
        ) from exc


def _load_details(approval: Approval) -> dict[str, Any]:
    try:
        details = json.loads(approval.request_details or "{}")
    except json.JSONDecodeError as exc:
        raise InvalidApprovalRequestError(
            "The stored approval request is malformed."
        ) from exc
    if not isinstance(details, dict):
        raise InvalidApprovalRequestError(
            "The stored approval request is malformed."
        )
    return details


def _execute_order_request(
    session: Session, approval: Approval, details: dict[str, Any], actor: ActorPrincipal
) -> str:
    operation = details.get("operation", "create")
    if operation == "update":
        order_id = int(details.get("order_id", 0))
        order = get_order_by_id(session, order_id, actor=actor)
        if order is None:
            raise InvalidApprovalRequestError("The requested order no longer exists.")
        expected_updated_at = details.get("expected_updated_at")
        if (
            expected_updated_at is not None
            and order.updated_at.isoformat() != str(expected_updated_at)
        ):
            raise InvalidApprovalRequestError(
                "The order changed after the request; submit a new update."
            )
        order_changes = {
            key: details[key]
            for key in (
                "customer_id",
                "product_id",
                "quantity",
                "delivery_date",
                "delivery_time",
                "delivery_address",
                "notes",
            )
            if key in details
        }
        try:
            update_data = OrderUpdate.model_validate(order_changes)
        except ValidationError as exc:
            raise InvalidApprovalRequestError(
                "The order update is invalid; prepare it again."
            ) from exc
        expected_total = details.get("expected_total_amount")
        new_product_id = (
            update_data.product_id
            if update_data.product_id is not None
            else order.product_id
        )
        product = session.get(Product, new_product_id)
        if product is None or (
            update_data.product_id is not None and not product.is_active
        ):
            raise InvalidApprovalRequestError(
                "The selected product is no longer available."
            )
        if (
            "expected_product_price" in details
            and Decimal(str(details["expected_product_price"])) != product.price
        ):
            raise InvalidApprovalRequestError(
                "The product price changed after the request."
            )
        quantity = (
            update_data.quantity
            if update_data.quantity is not None
            else order.quantity
        )
        unit_price = (
            product.price
            if new_product_id != order.product_id
            else order.unit_price
        )
        computed_total = calculate_order_amounts(quantity, unit_price).total_amount
        if (
            expected_total is not None
            and Decimal(str(expected_total)) != computed_total
        ):
            raise InvalidApprovalRequestError(
                "The order total changed; submit a new update for approval."
            )
        updated = update_order(session, order_id, update_data, actor=actor)
        return f"Order {updated.order_number} was updated after owner approval."
    if operation != "create":
        raise InvalidApprovalRequestError("The requested order operation is unsupported.")
    try:
        order_data = OrderCreate.model_validate(
            {
                **{
                    key: details[key]
                    for key in (
                        "customer_id",
                        "product_id",
                        "quantity",
                        "delivery_date",
                        "delivery_time",
                        "delivery_address",
                        "notes",
                    )
                    if key in details
                },
                "advance_amount": Decimal("0.00"),
            }
        )
    except ValidationError as exc:
        raise InvalidApprovalRequestError(
            "The order details are invalid; request an updated draft."
        ) from exc
    product = session.get(Product, order_data.product_id)
    if product is None or not product.is_active:
        raise InvalidApprovalRequestError(
            "The selected product is no longer active."
        )
    expected_price = details.get("expected_product_price")
    if expected_price is not None and Decimal(str(expected_price)) != product.price:
        raise InvalidApprovalRequestError(
            "The product price changed after the request; prepare a new draft."
        )
    expected_total = details.get("expected_total_amount")
    computed_total = calculate_order_amounts(
        order_data.quantity, product.price
    ).total_amount
    if expected_total is not None and Decimal(str(expected_total)) != computed_total:
        raise InvalidApprovalRequestError(
            "The order total changed after the request; prepare a new draft."
        )
    order = create_order(
        session,
        order_data,
        actor=actor,
        allow_possible_duplicate=False,
    )
    approval.order_id = order.id
    approval.entity_type = "order"
    approval.entity_id = str(order.id)
    return f"Order {order.order_number} was created after owner approval."


def _execute_approval_action(
    session: Session,
    approval: Approval,
    details: dict[str, Any],
    actor: ActorPrincipal,
    *,
    payment_evidence_verified: bool,
) -> str:
    action = approval.action_type
    if action in {
        ActionCategory.NORMAL_ORDER_CREATION.value,
        ActionCategory.HIGH_VALUE_ORDER_CREATION.value,
    }:
        return _execute_order_request(session, approval, details, actor)

    if action == ActionCategory.ORDER_CANCELLATION.value:
        order_id = int(details.get("order_id", approval.order_id or 0))
        order = get_order_by_id(session, order_id, actor=actor)
        if order is None:
            raise InvalidApprovalRequestError("The requested order no longer exists.")
        expected_customer_id = details.get("customer_id")
        if (
            expected_customer_id is not None
            and order.customer_id != int(expected_customer_id)
        ):
            raise InvalidApprovalRequestError(
                "The order no longer matches the verified customer context."
            )
        reason = str(details.get("reason", "")).strip()
        if not reason:
            raise InvalidApprovalRequestError("A cancellation reason is required.")
        cancel_order(session, order.id, reason, actor=actor)
        return f"Order {order.order_number} was cancelled after owner approval."

    if action == ActionCategory.PAYMENT_CONFIRMATION.value:
        if not payment_evidence_verified:
            raise InvalidApprovalRequestError(
                "The owner must manually verify payment evidence."
            )
        order_id = int(details.get("order_id", approval.order_id or 0))
        order = get_order_by_id(session, order_id, actor=actor)
        if order is None:
            raise InvalidApprovalRequestError("The requested order no longer exists.")
        amount = Decimal(str(details.get("amount", "0")))
        method = str(details.get("payment_method", ""))
        record_payment(
            session,
            order_id,
            amount,
            payment_method=method,
            verified=True,
            actor=actor,
        )
        return f"Verified payment was recorded for order {order.order_number}."

    if action == ActionCategory.PRICE_MODIFICATION.value:
        operation = details.get("operation")
        product_payload = details.get("product")
        if not isinstance(product_payload, dict):
            raise InvalidApprovalRequestError(
                "The stored product change is incomplete."
            )
        product_data = ProductCreate.model_validate(product_payload)
        if operation == "create_product":
            product = create_product(session, product_data, actor=actor)
        elif operation == "update_product":
            product_id = int(details.get("product_id", 0))
            product = get_product_by_id(session, product_id)
            if product is None:
                raise InvalidApprovalRequestError(
                    "The product no longer exists."
                )
            original_price = Decimal(str(details.get("original_price", "-1")))
            if product.price != original_price:
                raise InvalidApprovalRequestError(
                    "The product price changed; submit a new approval request."
                )
            product = update_product(
                session, product_id, product_data, actor=actor
            )
        else:
            raise InvalidApprovalRequestError(
                "This price or discount operation is not implemented."
            )
        approval.entity_type = "product"
        approval.entity_id = str(product.id)
        return f"Product {product.name} was updated after owner approval."

    if action == ActionCategory.SENSITIVE_SETTINGS_CHANGE.value:
        settings = update_safety_settings(
            session,
            actor,
            high_value_order_threshold=(
                Decimal(str(details["high_value_order_threshold"]))
                if "high_value_order_threshold" in details
                else None
            ),
            max_discount_percent=(
                Decimal(str(details["max_discount_percent"]))
                if "max_discount_percent" in details
                else None
            ),
            reason=approval.reason or "Owner-approved safety settings update.",
        )
        return (
            "Safety settings updated: high-value threshold "
            f"{settings.high_value_order_threshold}, permitted discount "
            f"{settings.max_discount_percent}%."
        )

    raise InvalidApprovalRequestError("This approved action is not implemented.")


def _mark_failed(
    session: Session,
    approval_id: int,
    actor: ActorPrincipal,
    error: Exception,
) -> ApprovalDecision:
    session.rollback()
    approval = session.get(Approval, approval_id)
    if approval is None:
        raise ApprovalNotFoundError("Approval request not found.")
    now = _current_utc()
    approval.approval_status = "cancelled"
    approval.decided_by = actor.actor_id
    approval.processed_at = now
    approval.updated_at = now
    approval.execution_result = "failed"
    approval.execution_details = (
        "Approved action failed validation or execution; no automatic retry is allowed."
    )
    add_audit_event(
        session,
        event_type="approval_execution_failed",
        entity_type="approval",
        entity_id=approval.id,
        action=approval.action_type,
        result="failed",
        actor_id=actor.actor_id,
        actor_role=actor.role.value,
        approval_status="cancelled",
        approver_id=actor.actor_id,
        error_category=type(error).__name__,
        details={"reason": approval.execution_details},
    )
    _commit_approval_state(
        session,
        "The expired request could not be closed safely.",
    )
    return ApprovalDecision(
        approval=approval,
        success=False,
        execution_result="failed",
        message=(
            "The request was not executed. It is closed to prevent replay; "
            "review the details and submit a new request if appropriate."
        ),
    )


def approve_approval(
    session: Session,
    approval_id: int,
    *,
    actor: ActorPrincipal,
    decision_reason: str,
    payment_evidence_verified: bool = False,
) -> ApprovalDecision:
    """Claim, revalidate, and execute one pending request exactly once."""
    _require_owner(actor)
    if not decision_reason.strip():
        raise InvalidApprovalRequestError(
            "A reason is required to approve an action."
        )
    request = session.get(Approval, approval_id)
    if request is None:
        raise ApprovalNotFoundError("Approval request not found.")
    if request.approval_status != "pending":
        raise ApprovalAlreadyProcessedError(
            "This approval request has already been processed."
        )
    now = _current_utc()
    if request.expires_at is not None and _as_utc(request.expires_at) <= now:
        request.approval_status = "cancelled"
        request.execution_result = "expired"
        request.execution_details = "Request expired before owner decision."
        request.processed_at = now
        request.updated_at = now
        add_audit_event(
            session,
            event_type="approval_expired",
            entity_type="approval",
            entity_id=request.id,
            action=request.action_type,
            result="expired",
            actor_id=actor.actor_id,
            actor_role=actor.role.value,
            approval_status="cancelled",
        )
        _commit_approval_state(
            session,
            "The expired request could not be closed safely.",
        )
        raise ApprovalExpiredError("This approval request has expired.")
    if (
        request.action_type == ActionCategory.PAYMENT_CONFIRMATION.value
        and not payment_evidence_verified
    ):
        raise InvalidApprovalRequestError(
            "Manually verify payment evidence before approving this request."
        )

    claim = session.execute(
        update(Approval)
        .where(
            Approval.id == approval_id,
            Approval.approval_status == "pending",
        )
        .values(
            approval_status="processing",
            decided_by=actor.actor_id,
            decision_reason=_clean_string(decision_reason),
            updated_at=now,
        )
    )
    if claim.rowcount != 1:
        session.rollback()
        raise ApprovalAlreadyProcessedError(
            "This approval request has already been claimed or processed."
        )
    add_audit_event(
        session,
        event_type="approval_execution_started",
        entity_type="approval",
        entity_id=approval_id,
        action=request.action_type,
        result="processing",
        actor_id=actor.actor_id,
        actor_role=actor.role.value,
        approval_status="processing",
        approver_id=actor.actor_id,
        details={"decision_reason_provided": bool(decision_reason.strip())},
    )
    _commit_approval_state(
        session,
        "Unable to claim the request; no business action was started.",
    )
    session.refresh(request)

    request = session.get(Approval, approval_id)
    if request is None:
        raise ApprovalNotFoundError("Approval request not found.")
    try:
        details = _load_details(request)
        execution_details = _execute_approval_action(
            session,
            request,
            details,
            actor,
            payment_evidence_verified=payment_evidence_verified,
        )
    except (
        AuthorizationError,
        InvalidApprovalRequestError,
        OrderServiceError,
        ProductServiceError,
        SafetyConfigurationError,
        ValidationError,
        ValueError,
        SQLAlchemyError,
    ) as exc:
        return _mark_failed(session, approval_id, actor, exc)

    request = session.get(Approval, approval_id)
    if request is None:
        raise ApprovalNotFoundError("Approval request not found.")
    now = _current_utc()
    request.approval_status = "approved"
    request.approved_by = actor.actor_id
    request.decided_by = actor.actor_id
    request.decision_reason = _clean_string(decision_reason)
    request.processed_at = now
    request.updated_at = now
    request.execution_result = "executed"
    request.execution_details = _clean_string(execution_details)
    add_audit_event(
        session,
        event_type="approval_execution_completed",
        entity_type="approval",
        entity_id=request.id,
        action=request.action_type,
        result="success",
        actor_id=actor.actor_id,
        actor_role=actor.role.value,
        approval_status="approved",
        approver_id=actor.actor_id,
        details={"execution_result": execution_details},
    )
    _commit_approval_state(
        session,
        "The action may have executed, but approval status could not be finalized. "
        "Inspect approval and audit history before retrying.",
    )
    session.refresh(request)
    return ApprovalDecision(
        approval=request,
        success=True,
        execution_result="executed",
        message=_clean_string(execution_details),
    )


def reject_approval(
    session: Session,
    approval_id: int,
    *,
    actor: ActorPrincipal,
    rejection_reason: str | None = None,
) -> Approval:
    """Reject one pending request; a rejected request cannot be replayed."""
    _require_owner(actor)
    request = session.get(Approval, approval_id)
    if request is None:
        raise ApprovalNotFoundError("Approval request not found.")
    if request.approval_status != "pending":
        raise ApprovalAlreadyProcessedError(
            "This approval request has already been processed."
        )
    now = _current_utc()
    if request.expires_at is not None and _as_utc(request.expires_at) <= now:
        request.approval_status = "cancelled"
        request.execution_result = "expired"
        request.execution_details = "Request expired before owner decision."
        request.processed_at = now
        request.updated_at = now
        add_audit_event(
            session,
            event_type="approval_expired",
            entity_type="approval",
            entity_id=request.id,
            action=request.action_type,
            result="expired",
            actor_id=actor.actor_id,
            actor_role=actor.role.value,
            approval_status="cancelled",
        )
        _commit_approval_state(
            session,
            "The expired request could not be closed safely.",
        )
        raise ApprovalExpiredError("This approval request has expired.")

    claim = session.execute(
        update(Approval)
        .where(
            Approval.id == approval_id,
            Approval.approval_status == "pending",
        )
        .values(
            approval_status="rejected",
            decided_by=actor.actor_id,
            decision_reason=_clean_string(rejection_reason or "Rejected by owner."),
            rejection_reason=(
                _clean_string(rejection_reason) if rejection_reason else None
            ),
            processed_at=now,
            updated_at=now,
            execution_result="rejected",
            execution_details="Action was not executed.",
        )
    )
    if claim.rowcount != 1:
        session.rollback()
        raise ApprovalAlreadyProcessedError(
            "This approval request has already been claimed or processed."
        )
    add_audit_event(
        session,
        event_type="approval_rejected",
        entity_type="approval",
        entity_id=approval_id,
        action=request.action_type,
        result="rejected",
        actor_id=actor.actor_id,
        actor_role=actor.role.value,
        approval_status="rejected",
        approver_id=actor.actor_id,
        details={"rejection_reason_provided": bool(rejection_reason)},
    )
    _commit_approval_state(
        session,
        "The rejection could not be recorded safely.",
    )
    session.refresh(request)
    return request
