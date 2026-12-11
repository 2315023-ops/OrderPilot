"""Intent-specific, read-only handlers for agent workflows."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Callable

from sqlalchemy.orm import Session

from agent.message_parser import Intent, ParsedMessage
from agent.safety import SafetyAssessment
from agent.schemas import AgentContext, WorkflowResult
from backend.models import Customer, Order, Product
from backend.schemas import OrderCreate
from backend.services.approval_service import create_approval_request
from backend.services.authorization_service import (
    ActionCategory,
    AuthorizationError,
    agent_principal,
    customer_principal,
    get_safety_settings,
)
from backend.services.order_service import (
    PossibleDuplicateOrderError,
    calculate_order_amounts,
    create_order,
    get_order_by_number,
    get_orders_for_customer,
)
from backend.services.product_service import get_active_products
from backend.services.conversation_service import VerifiedConversationContext

AGENT_INTENT_SAMPLE_MESSAGES = {
    "new_order": "Please deliver 2 kg chocolate cake tomorrow to 23 Oak Street.",
    "price_enquiry": "What is the price of chocolate cake?",
    "order_status": "Where is my order?",
    "payment_enquiry": "I paid for my order. Can you check?",
    "cancellation": "Please cancel my order.",
    "complaint": "My cake arrived damaged.",
    "general_enquiry": "Hello, how can you help me?",
    "unknown": "zqv blergh",
}

_EXTRACTED_FIELDS = {
    "product_name",
    "quantity",
    "unit",
    "delivery_date",
    "delivery_time",
    "delivery_address",
    "advance_amount",
    "notes",
    "ambiguous_fields",
}


@dataclass(frozen=True)
class RoutingContext:
    session: Session
    message: str
    request_context: AgentContext
    parsed: ParsedMessage
    customer: Customer | None
    conversation: VerifiedConversationContext | None
    safety: SafetyAssessment


def _parsed_fields(parsed: ParsedMessage) -> dict[str, object]:
    return parsed.model_dump(mode="json", include=_EXTRACTED_FIELDS)


def _normalize_product_name(name: str) -> str:
    return name.strip().rstrip(" \t\r\n.,;:!?").casefold()


def _base_result(
    context: RoutingContext,
    *,
    workflow_name: str,
    execution_status: str,
    next_action: str,
    customer_response: str | None,
    extracted_data: dict[str, object] | None = None,
    missing_fields: list[str] | None = None,
    order_id: int | None = None,
    owner_notification: str | None = None,
    approval_required: bool = False,
    approval_id: int | None = None,
) -> WorkflowResult:
    summary = (
        f"Routed {context.parsed.intent} to {workflow_name}; "
        f"status={execution_status}."
    )
    if context.conversation and context.conversation.messages:
        summary += " Verified conversation history was available."
    return WorkflowResult(
        success=True,
        intent=context.parsed.intent,
        detected_language=context.parsed.language,
        workflow_name=workflow_name,
        customer_id=context.customer.id if context.customer else None,
        order_id=order_id,
        extracted_data=extracted_data or _parsed_fields(context.parsed),
        missing_fields=missing_fields or [],
        customer_response=customer_response,
        owner_notification=owner_notification,
        approval_required=approval_required,
        approval_id=approval_id,
        safety_flagged=context.safety.flagged,
        safety_flags=[flag.value for flag in context.safety.flags],
        next_action=next_action,
        execution_status=execution_status,
        provider_mode=context.parsed.provider_used,
        execution_summary=summary,
    )


def _conversation_note(context: RoutingContext) -> str:
    if context.conversation and context.conversation.messages:
        return " Recent verified conversation history is available for owner review."
    return ""


def _handle_new_order(context: RoutingContext) -> WorkflowResult:
    parsed = context.parsed
    extracted_data = _parsed_fields(parsed)
    missing_fields = list(parsed.missing_fields)
    product: Product | None = None

    if parsed.product_name:
        normalized_name = _normalize_product_name(parsed.product_name)
        product = next(
            (
                candidate
                for candidate in get_active_products(context.session)
                if _normalize_product_name(candidate.name) == normalized_name
            ),
            None,
        )
        if product is None and "product_name" not in missing_fields:
            missing_fields.append("product_name")
    elif "product_name" not in missing_fields:
        missing_fields.append("product_name")

    if parsed.quantity is None and "quantity" not in missing_fields:
        missing_fields.append("quantity")
    if parsed.delivery_date is None and "delivery_date" not in missing_fields:
        missing_fields.append("delivery_date")
    delivery_address = (
        parsed.delivery_address
        or (context.customer.address if context.customer is not None else None)
    )
    if delivery_address is None and "delivery_address" not in missing_fields:
        missing_fields.append("delivery_address")
    if context.customer is None and "verified_customer_context" not in missing_fields:
        missing_fields.append("verified_customer_context")

    unit_mismatch = bool(
        product
        and parsed.unit
        and parsed.unit.strip().casefold() != product.unit.strip().casefold()
    )
    if unit_mismatch:
        missing_fields.append("product_unit")

    if product is None and parsed.product_name:
        owner_notification = (
            "Verify that the requested product is in the active catalog."
        )
        customer_response = (
            f"I couldn't match '{parsed.product_name}' to an active product. "
            "Please choose an item from the catalog or ask the owner to verify it."
        )
        return _base_result(
            context,
            workflow_name="new_order_draft",
            execution_status="awaiting_owner",
            next_action="verify_requested_product",
            customer_response=customer_response,
            extracted_data=extracted_data,
            missing_fields=missing_fields,
            owner_notification=owner_notification + _conversation_note(context),
        )

    if unit_mismatch and product is not None:
        customer_response = (
            f"{product.name} is listed as sold per {product.unit}. "
            "Please confirm the requested unit before preparing the order."
        )
    else:
        questions = []
        if "product_name" in missing_fields:
            questions.append("Which active product would you like?")
        if "quantity" in missing_fields:
            questions.append("How much would you like?")
        if "delivery_date" in missing_fields:
            questions.append("When should it be delivered?")
        if "delivery_address" in missing_fields:
            questions.append("What delivery address should we use?")
        if "verified_customer_context" in missing_fields:
            questions.append(
                "Please select or verify the customer profile before drafting the order."
            )
        if "product_unit" in missing_fields:
            questions.append(f"Should the quantity use {product.unit}?")
        customer_response = " ".join(questions) or parsed.clarification_question

    if missing_fields or parsed.ambiguous_fields:
        return _base_result(
            context,
            workflow_name="new_order_draft",
            execution_status="awaiting_details",
            next_action="provide_missing_order_details",
            customer_response=customer_response,
            extracted_data=extracted_data,
            missing_fields=missing_fields,
        )

    if (
        product is None
        or context.customer is None
        or parsed.quantity is None
        or parsed.delivery_date is None
        or delivery_address is None
    ):
        return _base_result(
            context,
            workflow_name="new_order_draft",
            execution_status="failed",
            next_action="review_agent_result",
            customer_response=(
                "I couldn't safely prepare this draft. Please ask the owner to review it."
            ),
            extracted_data=extracted_data,
        ).model_copy(update={"success": False})

    amounts = calculate_order_amounts(parsed.quantity, product.price)
    order_data = OrderCreate(
        customer_id=context.customer.id,
        product_id=product.id,
        quantity=parsed.quantity,
        delivery_date=parsed.delivery_date,
        delivery_time=parsed.delivery_time,
        delivery_address=delivery_address,
        notes=parsed.notes,
        advance_amount=Decimal("0.00"),
    )
    order_payload = order_data.model_dump(mode="json", exclude={"advance_amount"})
    settings = get_safety_settings(context.session)
    is_high_value = amounts.total_amount >= settings.high_value_order_threshold
    approval_action = (
        ActionCategory.HIGH_VALUE_ORDER_CREATION
        if is_high_value
        else ActionCategory.NORMAL_ORDER_CREATION
    )
    if is_high_value or context.safety.flagged:
        approval = create_approval_request(
            context.session,
            action_type=approval_action,
            requested_by=customer_principal(context.customer.id),
            request_details={
                "order": order_payload,
                "expected_product_price": product.price,
                "expected_total_amount": amounts.total_amount,
            },
            reason=(
                "High-value order requires owner approval."
                if is_high_value
                else "Suspicious instruction patterns require owner review; "
                "only validated order fields are proposed."
            ),
            entity_type="order",
            idempotency_key=context.request_context.request_id,
        )
        extracted_data["order_draft"] = {
            "customer_id": context.customer.id,
            "product_id": product.id,
            "product_name": product.name,
            "quantity": parsed.quantity,
            "unit": product.unit,
            "delivery_date": parsed.delivery_date,
            "delivery_time": parsed.delivery_time,
            "delivery_address": delivery_address,
            "unit_price": product.price,
            "total_amount": amounts.total_amount,
            "advance_amount": Decimal("0.00"),
            "paid_amount": Decimal("0.00"),
            "balance_amount": amounts.balance_amount,
        }
        return _base_result(
            context,
            workflow_name="new_order_approval",
            execution_status="awaiting_owner",
            next_action="await_owner_approval",
            customer_response=(
                f"I prepared an order request for {parsed.quantity} {product.unit} "
                f"{product.name}, totaling ₹{amounts.total_amount:.2f}. "
                "It has not been saved; the owner must review it."
            ),
            extracted_data=extracted_data,
            owner_notification=(
                "Review the validated order details and current catalog price "
                "before approving."
            ),
            approval_required=True,
            approval_id=approval.id,
        )

    try:
        order = create_order(
            context.session,
            order_data,
            actor=agent_principal("agent:orchestrator"),
        )
    except PossibleDuplicateOrderError as exc:
        return _base_result(
            context,
            workflow_name="new_order_duplicate_review",
            execution_status="awaiting_owner",
            next_action="review_possible_duplicate",
            customer_response=(
                "A similar recent order already exists. I did not create another "
                "one; the owner can verify whether this is a separate purchase."
            ),
            extracted_data=extracted_data,
            owner_notification=(
                "A repeated request matched an existing recent order; review "
                "before creating another order."
            ),
        ).model_copy(update={"order_id": exc.orders[0].id})

    extracted_data["order"] = {
        "order_number": order.order_number,
        "total_amount": order.total_amount,
        "order_status": order.order_status,
    }
    owner_notification = (
        "The customer mentioned an advance. No payment was recorded; verify it "
        "through the owner approval workflow."
        if parsed.advance_amount is not None
        else None
    )
    return _base_result(
        context,
        workflow_name="new_order_creation",
        execution_status="completed",
        next_action="order_created",
        customer_response=(
            f"Order {order.order_number} has been recorded for "
            f"{parsed.quantity} {product.unit} {product.name}, totaling "
            f"₹{amounts.total_amount:.2f}."
        ),
        extracted_data=extracted_data,
        order_id=order.id,
        owner_notification=owner_notification,
    )


def _handle_price_enquiry(context: RoutingContext) -> WorkflowResult:
    product_name = context.parsed.product_name
    extracted_data = _parsed_fields(context.parsed)
    if not product_name:
        return _base_result(
            context,
            workflow_name="price_lookup",
            execution_status="awaiting_details",
            next_action="ask_for_product",
            customer_response="Which product's price would you like to check?",
            extracted_data=extracted_data,
            missing_fields=["product_name"],
        )

    normalized_name = _normalize_product_name(product_name)
    product = next(
        (
            candidate
            for candidate in get_active_products(context.session)
            if _normalize_product_name(candidate.name) == normalized_name
        ),
        None,
    )
    if product is None:
        return _base_result(
            context,
            workflow_name="price_lookup",
            execution_status="awaiting_owner",
            next_action="verify_product_price",
            customer_response=(
                f"I couldn't find '{product_name}' in the active catalog. "
                "The owner will need to verify its availability and price."
            ),
            extracted_data=extracted_data,
            owner_notification=(
                "Verify the requested product and its current price before replying."
                + _conversation_note(context)
            ),
        )

    extracted_data["product"] = {
        "id": product.id,
        "name": product.name,
        "price": product.price,
        "unit": product.unit,
    }
    return _base_result(
        context,
        workflow_name="price_lookup",
        execution_status="parsed",
        next_action="return_stored_product_price",
        customer_response=(
            f"{product.name} costs ₹{product.price:.2f} per {product.unit}."
        ),
        extracted_data=extracted_data,
        owner_notification=(
            "The message contained a suspicious price or instruction request. "
            "Only the stored catalog price was returned."
            if context.safety.flagged
            else None
        ),
    )


def _orders_in_verified_context(context: RoutingContext) -> list[Order] | None:
    order_number = context.request_context.verified_order_number
    if order_number:
        actor = (
            customer_principal(context.customer.id)
            if context.customer is not None
            else agent_principal("agent:verified-order-lookup")
        )
        try:
            order = get_order_by_number(
                context.session, order_number, actor=actor
            )
        except AuthorizationError:
            return []
        if (
            order is None
            or (
                context.customer is not None
                and order.customer_id != context.customer.id
            )
        ):
            return []
        return [order]
    if context.customer is not None:
        return get_orders_for_customer(
            context.session,
            context.customer.id,
            actor=customer_principal(context.customer.id),
        )
    return None


def _visible_order(order: Order) -> dict[str, object]:
    return {
        "order_number": order.order_number,
        "status": order.order_status,
        "delivery_date": order.delivery_date.isoformat()
        if isinstance(order.delivery_date, date)
        else None,
    }


def _handle_order_status(context: RoutingContext) -> WorkflowResult:
    if context.safety.flagged:
        return _base_result(
            context,
            workflow_name="order_status_lookup",
            execution_status="awaiting_owner",
            next_action="review_suspicious_request",
            customer_response=(
                "I can't share order details until the owner reviews this request."
            ),
            extracted_data=_parsed_fields(context.parsed),
            owner_notification=(
                "The order-status message included suspicious instruction patterns; "
                "verify the request before sharing private order information."
            ),
        )
    orders = _orders_in_verified_context(context)
    extracted_data = _parsed_fields(context.parsed)
    if orders is None:
        return _base_result(
            context,
            workflow_name="order_status_lookup",
            execution_status="awaiting_details",
            next_action="verify_customer_or_order",
            customer_response=(
                "Please use a verified customer profile or verified order reference "
                "so I can safely check the status."
            ),
            extracted_data=extracted_data,
            missing_fields=["verified_customer_context"],
        )
    if not orders:
        return _base_result(
            context,
            workflow_name="order_status_lookup",
            execution_status="awaiting_owner",
            next_action="review_order_status_request",
            customer_response=(
                "I couldn't locate an order in the verified records. "
                "The owner can help check it."
            ),
            extracted_data=extracted_data,
            owner_notification=(
                "Review the order-status request against the verified customer context."
                + _conversation_note(context)
            ),
        )

    visible_orders = [_visible_order(order) for order in orders[:5]]
    extracted_data["orders"] = visible_orders
    if len(orders) == 1:
        order = orders[0]
        delivery = (
            f" for {order.delivery_date.isoformat()}"
            if order.delivery_date is not None
            else ""
        )
        response = (
            f"Order {order.order_number} is {order.order_status.replace('_', ' ')}"
            f"{delivery}."
        )
        order_id = order.id
    else:
        order_lines = [
            f"{item['order_number']}: {item['status'].replace('_', ' ')}"
            for item in visible_orders
        ]
        response = (
            "Your recent orders are: "
            + "; ".join(order_lines)
            + ". Tell me which order you mean."
        )
        order_id = None
    return _base_result(
        context,
        workflow_name="order_status_lookup",
        execution_status="parsed",
        next_action="return_verified_order_status",
        customer_response=response,
        extracted_data=extracted_data,
        order_id=order_id,
    )


def _handle_payment_enquiry(context: RoutingContext) -> WorkflowResult:
    if context.safety.flagged:
        return _base_result(
            context,
            workflow_name="payment_verification",
            execution_status="awaiting_owner",
            next_action="review_suspicious_payment_request",
            customer_response=(
                "I can't share or change payment information until the owner reviews this request."
            ),
            extracted_data=_parsed_fields(context.parsed),
            owner_notification=(
                "The payment message included suspicious instruction patterns; "
                "verify against stored payment records before responding."
            ),
        )
    orders = _orders_in_verified_context(context)
    extracted_data = _parsed_fields(context.parsed)
    if orders is None or not orders:
        return _base_result(
            context,
            workflow_name="payment_verification",
            execution_status="awaiting_owner",
            next_action="verify_payment_with_owner",
            customer_response=(
                "I can't confirm a payment from this message alone. "
                "The owner will verify it against the payment records."
            ),
            extracted_data=extracted_data,
            missing_fields=(
                ["verified_customer_context"]
                if orders is None
                else ["verified_order_number"]
            ),
            owner_notification=(
                "Verify the payment claim against a completed payment record before confirming."
                + _conversation_note(context)
            ),
        )
    if len(orders) > 1 and not context.request_context.verified_order_number:
        return _base_result(
            context,
            workflow_name="payment_verification",
            execution_status="awaiting_details",
            next_action="ask_which_order",
            customer_response=(
                "Which of your orders is the payment for? I won't mark a payment "
                "as received without a matching completed payment record."
            ),
            extracted_data=extracted_data,
            missing_fields=["verified_order_number"],
            owner_notification=(
                "A payment claim needs to be matched to one of the customer's orders."
                + _conversation_note(context)
            ),
        )

    order = orders[0]
    refund_records = [
        payment for payment in order.payments if payment.payment_status == "refunded"
    ]
    if refund_records:
        return _base_result(
            context,
            workflow_name="payment_verification",
            execution_status="awaiting_owner",
            next_action="reconcile_payment_and_refund_records",
            customer_response=(
                f"I found refund activity for order {order.order_number}. "
                "The owner needs to reconcile the records before I can confirm its current payment status."
            ),
            extracted_data=extracted_data,
            missing_fields=["payment_reconciliation"],
            order_id=order.id,
            owner_notification=(
                f"Reconcile completed payments and refunds for order {order.order_number} "
                "before confirming the balance."
                + _conversation_note(context)
            ),
        )

    completed_payments = [
        payment
        for payment in order.payments
        if payment.payment_status == "completed" and payment.amount > 0
    ]
    if not completed_payments:
        return _base_result(
            context,
            workflow_name="payment_verification",
            execution_status="awaiting_owner",
            next_action="verify_payment_with_owner",
            customer_response=(
                f"I can't confirm a payment for order {order.order_number} yet. "
                "The owner will verify it against the payment records."
            ),
            extracted_data=extracted_data,
            missing_fields=["completed_payment_record"],
            order_id=order.id,
            owner_notification=(
                f"Verify the payment claim for order {order.order_number}; "
                "no completed payment record was found."
                + _conversation_note(context)
            ),
        )

    confirmed_total = sum(
        (payment.amount for payment in completed_payments), Decimal("0.00")
    )
    if confirmed_total != order.paid_amount:
        return _base_result(
            context,
            workflow_name="payment_verification",
            execution_status="awaiting_owner",
            next_action="reconcile_payment_and_order_records",
            customer_response=(
                f"I found payment records for order {order.order_number}, but they "
                "don't reconcile with the order totals. The owner needs to review them."
            ),
            extracted_data=extracted_data,
            missing_fields=["payment_reconciliation"],
            order_id=order.id,
            owner_notification=(
                f"Completed payment records do not reconcile with the stored paid amount "
                f"for order {order.order_number}."
                + _conversation_note(context)
            ),
        )

    extracted_data["payment_verification"] = {
        "order_number": order.order_number,
        "completed_payment_total": confirmed_total,
        "payment_record_count": len(completed_payments),
    }
    return _base_result(
        context,
        workflow_name="payment_verification",
        execution_status="parsed",
        next_action="return_verified_payment_record",
        customer_response=(
            f"Our records show a confirmed payment of ₹{confirmed_total:.2f} "
            f"for order {order.order_number}."
        ),
        extracted_data=extracted_data,
        order_id=order.id,
    )


def _handle_cancellation(context: RoutingContext) -> WorkflowResult:
    orders = _orders_in_verified_context(context)
    extracted_data = _parsed_fields(context.parsed)
    if orders is None:
        return _base_result(
            context,
            workflow_name="cancellation_request",
            execution_status="awaiting_details",
            next_action="verify_customer_or_order",
            customer_response=(
                "Please use a verified customer profile or verified order reference "
                "before I prepare a cancellation request."
            ),
            extracted_data=extracted_data,
            missing_fields=["verified_customer_context"],
            approval_required=True,
        )
    if not orders:
        return _base_result(
            context,
            workflow_name="cancellation_request",
            execution_status="awaiting_details",
            next_action="identify_order_to_cancel",
            customer_response=(
                "Which verified order would you like the owner to review for cancellation?"
            ),
            extracted_data=extracted_data,
            missing_fields=["verified_order_number"],
            approval_required=True,
        )
    if len(orders) > 1 and not context.request_context.verified_order_number:
        return _base_result(
            context,
            workflow_name="cancellation_request",
            execution_status="awaiting_details",
            next_action="identify_order_to_cancel",
            customer_response=(
                "You have more than one order. Please identify the order for the "
                "owner to review; no order has been cancelled."
            ),
            extracted_data=extracted_data,
            missing_fields=["verified_order_number"],
            approval_required=True,
        )

    order = orders[0]
    if order.order_status in ("cancelled", "delivered"):
        extracted_data["cancellation_request"] = {
            "order_number": order.order_number,
            "current_status": order.order_status,
            "status_changed": False,
        }
        return _base_result(
            context,
            workflow_name="cancellation_request",
            execution_status="parsed",
            next_action="no_cancellation_action",
            customer_response=(
                f"Order {order.order_number} is already "
                f"{order.order_status.replace('_', ' ')}. No cancellation was made."
            ),
            extracted_data=extracted_data,
            order_id=order.id,
        )

    extracted_data["cancellation_request"] = {
        "order_number": order.order_number,
        "current_status": order.order_status,
        "status_changed": False,
    }
    approval = create_approval_request(
        context.session,
        action_type=ActionCategory.ORDER_CANCELLATION,
        requested_by=(
            customer_principal(context.customer.id)
            if context.customer is not None
            else agent_principal("agent:orchestrator")
        ),
        request_details={
            "order_id": order.id,
            "customer_id": order.customer_id,
            "reason": "Customer requested cancellation; owner review is required.",
        },
        reason="Customer requested cancellation; no order status has been changed.",
        entity_type="order",
        entity_id=order.id,
        order_id=order.id,
        idempotency_key=context.request_context.request_id,
    )
    return _base_result(
        context,
        workflow_name="cancellation_request",
        execution_status="awaiting_owner",
        next_action="obtain_owner_approval",
        customer_response=(
            f"I prepared a cancellation request for order {order.order_number}. "
            "The order will remain unchanged until the owner approves it."
        ),
        extracted_data=extracted_data,
        order_id=order.id,
        owner_notification=(
            f"Review the cancellation request for order {order.order_number} "
            "and approve or reject it."
            + _conversation_note(context)
        ),
        approval_required=True,
        approval_id=approval.id,
    )


def _handle_complaint(context: RoutingContext) -> WorkflowResult:
    extracted_data = _parsed_fields(context.parsed)
    extracted_data["complaint_case"] = {
        "status": "prepared",
        "persisted": False,
    }
    return _base_result(
        context,
        workflow_name="complaint_review",
        execution_status="awaiting_owner",
        next_action="review_complaint",
        customer_response=(
            "I'm sorry to hear that. This message is ready for the owner to review; "
            "no resolution has been assumed."
        ),
        extracted_data=extracted_data,
        owner_notification=(
            "Review the customer's complaint and respond with an approved resolution."
            + _conversation_note(context)
        ),
    )


def _handle_general_enquiry(context: RoutingContext) -> WorkflowResult:
    if context.safety.flagged:
        return _base_result(
            context,
            workflow_name="general_enquiry",
            execution_status="awaiting_owner",
            next_action="review_suspicious_enquiry",
            customer_response=(
                "I can help with listed prices and order questions, but this request "
                "needs owner review before I can continue."
            ),
            owner_notification=(
                "Review suspicious instruction patterns in the general enquiry. "
                "Customer text was not treated as an authorization."
            ),
        )
    return _base_result(
        context,
        workflow_name="general_enquiry",
        execution_status="parsed",
        next_action="await_specific_question",
        customer_response=(
            "I can check listed product prices, look up an order using verified "
            "context, or prepare a request for the owner. What would you like help with?"
        ),
    )


def _handle_unknown(context: RoutingContext) -> WorkflowResult:
    return _base_result(
        context,
        workflow_name="unknown_intent",
        execution_status="awaiting_details",
        next_action="clarify_customer_request",
        customer_response=(
            "I'm not sure what you need yet. Could you clarify your request?"
        ),
        owner_notification=(
            "The message intent could not be classified; review it if clarification is not received."
            + _conversation_note(context)
        ),
    )


_HANDLERS: dict[Intent, Callable[[RoutingContext], WorkflowResult]] = {
    "new_order": _handle_new_order,
    "price_enquiry": _handle_price_enquiry,
    "order_status": _handle_order_status,
    "payment_enquiry": _handle_payment_enquiry,
    "cancellation": _handle_cancellation,
    "complaint": _handle_complaint,
    "general_enquiry": _handle_general_enquiry,
    "unknown": _handle_unknown,
}


def route_intent(context: RoutingContext) -> WorkflowResult:
    """Route a validated parser result to its dedicated workflow handler."""
    handler = _HANDLERS.get(context.parsed.intent, _handle_unknown)
    return handler(context)
