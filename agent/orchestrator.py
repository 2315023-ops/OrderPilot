"""Coordinate multilingual parsing, verified context, and intent routing."""

from datetime import datetime
from typing import Mapping

from pydantic import ValidationError
from sqlalchemy.orm import Session

from agent.message_parser import (
    MessageParserError,
    ParsedMessage,
    VerifiedCustomerProfile,
    parse_message,
)
from agent.safety import (
    SafetyValidationError,
    assess_customer_message,
    validate_extracted_order_fields,
)
from agent.router import RoutingContext, route_intent
from agent.schemas import AgentContext, WorkflowResult
from backend.models import Customer
from backend.services.approval_service import ApprovalServiceError
from backend.services.audit_service import AuditServiceError
from backend.services.authorization_service import (
    AuthorizationError,
    SafetyConfigurationError,
    customer_principal,
)
from backend.services.conversation_service import (
    ConversationServiceError,
    load_verified_conversation_context,
)
from backend.services.customer_service import (
    CustomerServiceError,
    get_customer_by_id,
)
from backend.services.order_service import OrderServiceError
from backend.services.product_service import ProductServiceError

def _failed_result() -> WorkflowResult:
    return WorkflowResult(
        success=False,
        intent="unknown",
        detected_language="Unknown",
        workflow_name="message_processing_error",
        extracted_data={},
        missing_fields=[],
        customer_response=(
            "I couldn't safely process this request. Please rephrase it or ask the owner."
        ),
        owner_notification=(
            "The agent could not validate this request. No order, payment, or cancellation action was taken."
        ),
        approval_required=False,
        approval_id=None,
        safety_flagged=False,
        safety_flags=[],
        next_action="review_agent_error",
        execution_status="failed",
        provider_mode="Unavailable",
        execution_summary=(
            "Message routing failed before a business action was completed."
        ),
    )


def _customer_profile(customer: Customer | None) -> VerifiedCustomerProfile | None:
    if customer is None:
        return None
    return VerifiedCustomerProfile(
        name=customer.name,
        phone=customer.phone,
        address=customer.address,
        preferred_language=customer.preferred_language,
    )


def orchestrate_message(
    session: Session,
    message: str,
    *,
    context: AgentContext | Mapping[str, object] | None = None,
    demo_mode: bool | None = None,
    now: datetime | None = None,
    timezone_name: str | None = None,
) -> WorkflowResult:
    """Parse and safely route one message without performing external actions.

    Verified identity and order references must come from an authenticated
    channel or an explicit owner selection, never from message text.
    """
    try:
        request_context = (
            context
            if isinstance(context, AgentContext)
            else AgentContext.model_validate(context or {})
        )
    except ValidationError:
        return _failed_result()

    safety_assessment = assess_customer_message(message)
    customer = None
    try:
        if request_context.verified_customer_id is not None:
            customer = get_customer_by_id(
                session,
                request_context.verified_customer_id,
                actor=customer_principal(request_context.verified_customer_id),
            )
            if customer is None:
                return _failed_result()

        conversation = load_verified_conversation_context(
            session,
            verified_customer_id=(
                customer.id if customer is not None else None
            ),
            channel=request_context.channel,
            conversation_id=request_context.conversation_id,
        )
        parsed_result = parse_message(
            message,
            demo_mode=demo_mode,
            customer_profile=_customer_profile(customer),
            now=now,
            timezone_name=timezone_name,
        )
        parsed = ParsedMessage.model_validate(parsed_result.model_dump(mode="python"))
        validate_extracted_order_fields(
            quantity=parsed.quantity,
            advance_amount=parsed.advance_amount,
        )
        result = route_intent(
            RoutingContext(
                session=session,
                message=message,
                request_context=request_context,
                parsed=parsed,
                customer=customer,
                conversation=conversation,
                safety=safety_assessment,
            )
        )
        return WorkflowResult.model_validate(result.model_dump(mode="python"))
    except (
        MessageParserError,
        ValidationError,
        CustomerServiceError,
        ConversationServiceError,
        OrderServiceError,
        ProductServiceError,
        ApprovalServiceError,
        AuditServiceError,
        AuthorizationError,
        SafetyConfigurationError,
        SafetyValidationError,
    ):
        return _failed_result()
