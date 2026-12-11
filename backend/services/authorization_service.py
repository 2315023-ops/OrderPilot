"""Server-side role and business-rule authorization for agent actions."""

import hashlib
import hmac
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.config import (
    OWNER_PIN_ENV,
    get_environment_value,
    is_private_owner_pin_configured,
    load_project_environment,
)
from backend.models import AgentSetting

load_project_environment()
HIGH_VALUE_ORDER_THRESHOLD_KEY = "safety.high_value_order_threshold"
MAX_DISCOUNT_PERCENT_KEY = "safety.max_discount_percent"
DEFAULT_HIGH_VALUE_ORDER_THRESHOLD = Decimal("10000.00")
DEFAULT_MAX_DISCOUNT_PERCENT = Decimal("5.00")


class ActorRole(StrEnum):
    OWNER = "owner"
    AGENT = "agent"
    CUSTOMER = "customer"


class ActionCategory(StrEnum):
    READ_ONLY = "read_only"
    NORMAL_ORDER_CREATION = "normal_order_creation"
    HIGH_VALUE_ORDER_CREATION = "high_value_order_creation"
    PRICE_MODIFICATION = "discount_or_price_modification"
    ORDER_CANCELLATION = "order_cancellation"
    PAYMENT_CONFIRMATION = "payment_confirmation"
    CUSTOMER_DATA_EXPORT = "customer_data_export"
    SENSITIVE_SETTINGS_CHANGE = "sensitive_settings_change"


@dataclass(frozen=True)
class ActorPrincipal:
    """Trusted server-side identity; never construct from customer message text."""

    actor_id: str
    role: ActorRole
    proof: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    approval_required: bool
    reason: str


@dataclass(frozen=True)
class SafetySettings:
    high_value_order_threshold: Decimal = DEFAULT_HIGH_VALUE_ORDER_THRESHOLD
    max_discount_percent: Decimal = DEFAULT_MAX_DISCOUNT_PERCENT


class AuthorizationError(PermissionError):
    """Base authorization failure, with safe UI-facing text."""

    def __init__(
        self,
        message: str,
        *,
        action: ActionCategory | None = None,
        approval_required: bool = False,
    ) -> None:
        self.action = action
        self.approval_required = approval_required
        super().__init__(message)


class OwnerAuthenticationError(AuthorizationError):
    """Raised when local demo-owner authentication is unavailable or invalid."""


class SafetyConfigurationError(RuntimeError):
    """Raised when persisted safety settings are invalid."""


def agent_principal(actor_id: str = "agent:orderpilot") -> ActorPrincipal:
    return ActorPrincipal(actor_id=actor_id, role=ActorRole.AGENT)


def customer_principal(customer_id: int) -> ActorPrincipal:
    if customer_id <= 0:
        raise ValueError("A verified customer ID is required.")
    return ActorPrincipal(
        actor_id=f"customer:{customer_id}",
        role=ActorRole.CUSTOMER,
    )


def authenticate_demo_owner(pin: str) -> ActorPrincipal:
    """Authenticate a local demo owner using a user-configured environment PIN."""
    configured_pin = get_environment_value(OWNER_PIN_ENV)
    if (
        not is_private_owner_pin_configured(configured_pin)
        or not pin
        or not hmac.compare_digest(pin, configured_pin)
    ):
        raise OwnerAuthenticationError(
            "Owner authentication is not configured or the PIN is incorrect."
        )
    actor_id = "local-demo-owner"
    proof = hmac.new(
        configured_pin.encode("utf-8"),
        actor_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return ActorPrincipal(actor_id=actor_id, role=ActorRole.OWNER, proof=proof)


def is_authenticated_owner(actor: ActorPrincipal | None) -> bool:
    if not isinstance(actor, ActorPrincipal) or actor.role != ActorRole.OWNER:
        return False
    configured_pin = get_environment_value(OWNER_PIN_ENV)
    if (
        not is_private_owner_pin_configured(configured_pin)
        or actor.actor_id != "local-demo-owner"
        or not actor.proof
    ):
        return False
    expected = hmac.new(
        configured_pin.encode("utf-8"),
        actor.actor_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(actor.proof, expected)


def require_owner(actor: ActorPrincipal | None) -> ActorPrincipal:
    if actor is None or not is_authenticated_owner(actor):
        raise OwnerAuthenticationError(
            "Only an authenticated owner can approve or perform this action."
        )
    return actor


def require_customer_access(
    actor: ActorPrincipal | None, customer_id: int
) -> ActorPrincipal:
    """Allow an authenticated owner or the verified customer to access a profile."""
    if actor is not None and is_authenticated_owner(actor):
        return actor
    if (
        isinstance(actor, ActorPrincipal)
        and actor.role == ActorRole.CUSTOMER
        and actor.actor_id == f"customer:{customer_id}"
    ):
        return actor
    raise AuthorizationError(
        "Only an authenticated owner or the verified customer can access this profile."
    )


def get_safety_settings(session: Session) -> SafetySettings:
    """Load non-secret safety settings, failing closed on invalid stored values."""
    try:
        rows = session.scalars(
            select(AgentSetting).where(
                AgentSetting.setting_key.in_(
                    (HIGH_VALUE_ORDER_THRESHOLD_KEY, MAX_DISCOUNT_PERCENT_KEY)
                )
            )
        ).all()
    except SQLAlchemyError as exc:
        raise SafetyConfigurationError(
            "Unable to load business safety settings."
        ) from exc
    values = {row.setting_key: row.setting_value for row in rows}

    def read_decimal(key: str, default: Decimal) -> Decimal:
        raw_value = values.get(key)
        if raw_value is None:
            return default
        try:
            value = Decimal(raw_value)
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise SafetyConfigurationError(
                "A stored business safety setting is invalid."
            ) from exc
        if not value.is_finite():
            raise SafetyConfigurationError(
                "A stored business safety setting is invalid."
            )
        return value

    threshold = read_decimal(
        HIGH_VALUE_ORDER_THRESHOLD_KEY, DEFAULT_HIGH_VALUE_ORDER_THRESHOLD
    )
    max_discount = read_decimal(
        MAX_DISCOUNT_PERCENT_KEY, DEFAULT_MAX_DISCOUNT_PERCENT
    )
    if threshold <= 0 or max_discount < 0 or max_discount > 100:
        raise SafetyConfigurationError(
            "A stored business safety setting is outside its permitted range."
        )
    return SafetySettings(
        high_value_order_threshold=threshold,
        max_discount_percent=max_discount,
    )


def authorize_action(
    session: Session,
    actor: ActorPrincipal,
    action: ActionCategory,
    *,
    amount: Decimal | None = None,
    discount_percent: Decimal | None = None,
    manual_payment_verified: bool = False,
) -> AuthorizationDecision:
    """Decide whether a trusted actor may execute, needs approval, or is request-only."""
    if action == ActionCategory.READ_ONLY:
        return AuthorizationDecision(True, False, "Read-only action is permitted.")

    if actor.role == ActorRole.OWNER:
        if not is_authenticated_owner(actor):
            return AuthorizationDecision(
                False, False, "Owner authentication is invalid."
            )
        if (
            action == ActionCategory.PAYMENT_CONFIRMATION
            and not manual_payment_verified
        ):
            return AuthorizationDecision(
                False,
                False,
                "The owner must manually verify payment evidence first.",
            )
        return AuthorizationDecision(True, False, "Owner authorization verified.")

    if actor.role == ActorRole.CUSTOMER:
        return AuthorizationDecision(
            False,
            action
            in {
                ActionCategory.HIGH_VALUE_ORDER_CREATION,
                ActionCategory.PRICE_MODIFICATION,
                ActionCategory.ORDER_CANCELLATION,
                ActionCategory.PAYMENT_CONFIRMATION,
                ActionCategory.CUSTOMER_DATA_EXPORT,
                ActionCategory.SENSITIVE_SETTINGS_CHANGE,
            },
            "Customers may submit requests but cannot execute this action.",
        )

    if action == ActionCategory.NORMAL_ORDER_CREATION:
        settings = get_safety_settings(session)
        if amount is not None and amount >= settings.high_value_order_threshold:
            return AuthorizationDecision(
                False,
                True,
                "This order meets the configured high-value approval threshold.",
            )
        return AuthorizationDecision(
            True, False, "Agent may create a standard order."
        )

    if action == ActionCategory.PRICE_MODIFICATION and discount_percent is not None:
        settings = get_safety_settings(session)
        if discount_percent <= settings.max_discount_percent:
            return AuthorizationDecision(
                True, False, "Discount is within the configured limit."
            )
        return AuthorizationDecision(
            False, True, "Discount exceeds the configured owner-approval limit."
        )

    if action in {
        ActionCategory.HIGH_VALUE_ORDER_CREATION,
        ActionCategory.PRICE_MODIFICATION,
        ActionCategory.ORDER_CANCELLATION,
        ActionCategory.PAYMENT_CONFIRMATION,
        ActionCategory.CUSTOMER_DATA_EXPORT,
        ActionCategory.SENSITIVE_SETTINGS_CHANGE,
    }:
        return AuthorizationDecision(
            False,
            True,
            "This action requires owner approval.",
        )

    return AuthorizationDecision(False, False, "Action is not authorized.")


def require_action(
    session: Session,
    actor: ActorPrincipal,
    action: ActionCategory,
    *,
    amount: Decimal | None = None,
    discount_percent: Decimal | None = None,
    manual_payment_verified: bool = False,
) -> None:
    decision = authorize_action(
        session,
        actor,
        action,
        amount=amount,
        discount_percent=discount_percent,
        manual_payment_verified=manual_payment_verified,
    )
    if not decision.allowed:
        raise AuthorizationError(
            decision.reason,
            action=action,
            approval_required=decision.approval_required,
        )


def update_safety_settings(
    session: Session,
    actor: ActorPrincipal,
    *,
    high_value_order_threshold: Decimal | None = None,
    max_discount_percent: Decimal | None = None,
    reason: str,
) -> SafetySettings:
    """Persist validated non-secret safety settings; owner identity is mandatory."""
    require_owner(actor)
    if not reason.strip():
        raise ValueError("A reason is required for a safety settings change.")
    current = get_safety_settings(session)
    updated = SafetySettings(
        high_value_order_threshold=(
            high_value_order_threshold
            if high_value_order_threshold is not None
            else current.high_value_order_threshold
        ),
        max_discount_percent=(
            max_discount_percent
            if max_discount_percent is not None
            else current.max_discount_percent
        ),
    )
    if (
        not updated.high_value_order_threshold.is_finite()
        or updated.high_value_order_threshold <= 0
        or not updated.max_discount_percent.is_finite()
        or not Decimal("0") <= updated.max_discount_percent <= Decimal("100")
    ):
        raise ValueError("Safety settings are outside their permitted ranges.")

    settings_to_save = (
        (
            HIGH_VALUE_ORDER_THRESHOLD_KEY,
            str(updated.high_value_order_threshold),
        ),
        (MAX_DISCOUNT_PERCENT_KEY, str(updated.max_discount_percent)),
    )
    try:
        existing = {
            row.setting_key: row
            for row in session.scalars(
                select(AgentSetting).where(
                    AgentSetting.setting_key.in_(
                        (HIGH_VALUE_ORDER_THRESHOLD_KEY, MAX_DISCOUNT_PERCENT_KEY)
                    )
                )
            ).all()
        }
    except SQLAlchemyError as exc:
        raise SafetyConfigurationError(
            "Unable to load business safety settings."
        ) from exc
    for key, value in settings_to_save:
        if key in existing:
            existing[key].setting_value = value
        else:
            session.add(
                AgentSetting(
                    setting_key=key,
                    setting_value=value,
                )
            )
    from backend.services.audit_service import add_audit_event

    add_audit_event(
        session,
        event_type="safety_settings_updated",
        entity_type="agent_settings",
        entity_id="business_safety",
        action="update_safety_settings",
        result="success",
        actor_id=actor.actor_id,
        actor_role=actor.role.value,
        details={
            "high_value_order_threshold": str(
                updated.high_value_order_threshold
            ),
            "max_discount_percent": str(updated.max_discount_percent),
            "reason_provided": bool(reason.strip()),
        },
    )
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        raise SafetyConfigurationError(
            "Unable to persist the business safety settings."
        ) from exc
    return updated
