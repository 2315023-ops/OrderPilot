"""Streamlit preview for orchestrated multilingual message workflows."""

import os
from datetime import datetime

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agent.message_parser import DEMO_SAMPLE_MESSAGES
from agent.orchestrator import orchestrate_message
from agent.router import AGENT_INTENT_SAMPLE_MESSAGES
from agent.schemas import AgentContext, WorkflowResult
from backend.database import SessionLocal
from backend.models import Customer
from backend.services.approval_service import (
    ApprovalServiceError,
    get_pending_approvals,
)
approval_notice = st.session_state.pop("agent_console_approval_notice", None)
if approval_notice:
    level, message = approval_notice
    if level == "success":
        st.success(message)
    else:
        st.error(message)
from backend.services.authorization_service import (
    ActorPrincipal,
    OwnerAuthenticationError,
    is_authenticated_owner,
)
from backend.services.customer_service import (
    CustomerServiceError,
    get_all_customers,
)
from frontend.approvals import render_approval_decision
from frontend.theme import render_page_header
from integrations.telegram_bot import simulate_telegram_message


class AgentConsoleProcessingError(RuntimeError):
    """Raised when a console workflow cannot access its database safely."""


_SAMPLE_MESSAGES = {
    **{
        f"Language sample: {language}": message
        for language, message in DEMO_SAMPLE_MESSAGES.items()
    },
    **{
        f"Intent sample: {intent.replace('_', ' ').title()}": message
        for intent, message in AGENT_INTENT_SAMPLE_MESSAGES.items()
    },
}


def process_agent_message(
    session: Session,
    message: str,
    *,
    verified_customer_id: int | None,
    demo_mode: bool,
    now: datetime | None = None,
    timezone_name: str | None = None,
) -> WorkflowResult:
    """Process a message through the existing parser, safety layer, and orchestrator."""
    context = AgentContext(
        channel="streamlit",
        verified_customer_id=verified_customer_id,
    )
    try:
        return orchestrate_message(
            session,
            message,
            context=context,
            demo_mode=demo_mode,
            now=now,
            timezone_name=timezone_name,
        )
    except SQLAlchemyError as exc:
        raise AgentConsoleProcessingError(
            "The workflow could not access the database safely."
        ) from exc


def _load_selected_sample() -> None:
    selected_sample = st.session_state.get(
        "agent_console_sample", "Custom message"
    )
    st.session_state["agent_console_message"] = _SAMPLE_MESSAGES.get(
        selected_sample, ""
    )
    st.session_state.pop("agent_console_workflow", None)


def _clear_agent_workflow() -> None:
    st.session_state.pop("agent_console_workflow", None)


def _load_customers(actor: ActorPrincipal) -> list[Customer]:
    try:
        with SessionLocal() as session:
            return get_all_customers(session, actor=actor)
    except (CustomerServiceError, OwnerAuthenticationError):
        st.error("Customer context could not be loaded from the database.")
    except SQLAlchemyError:
        st.error("Customer context could not be loaded from the database.")
    return []


def _render_workflow_result(result: dict[str, object]) -> None:
    st.divider()
    st.subheader("Message workflow")
    st.text_area(
        "Original customer message",
        value=str(result["original_message"]),
        disabled=True,
        key="agent_console_original_preview",
    )
    workflow = result["workflow"]
    if workflow["execution_status"] == "completed":
        st.success("The permitted workflow action completed and was recorded.")
    elif workflow["execution_status"] == "failed":
        st.error(
            workflow["customer_response"]
            or "The workflow failed safely; no action was confirmed."
        )
    elif workflow["approval_required"]:
        st.warning(
            "This request is pending owner approval. No restricted action has run."
        )
    else:
        st.caption(
            "Customer responses are previews only; no external message is sent."
        )
    columns = st.columns(4)
    columns[0].metric("Language", workflow["detected_language"])
    columns[1].metric("Intent", workflow["intent"].replace("_", " ").title())
    columns[2].metric("Workflow", workflow["workflow_name"].replace("_", " ").title())
    columns[3].metric(
        "Execution status", workflow["execution_status"].replace("_", " ").title()
    )

    st.markdown("#### Workflow path")
    message_column, interpret_column, details_column = st.columns(3)
    message_column.markdown("**01 · Message**")
    message_column.caption("Received")
    interpret_column.markdown("**02 · Interpret**")
    interpret_column.caption(
        f"{workflow['detected_language']} · "
        f"{workflow['intent'].replace('_', ' ')}"
    )
    details_column.markdown("**03 · Details**")
    details_column.caption(
        "Clarification needed"
        if workflow["missing_fields"]
        else "Required fields checked"
    )
    safety_column, outcome_column = st.columns(2)
    safety_column.markdown("**04 · Safety**")
    safety_column.caption(
        "Owner review required"
        if workflow["approval_required"]
        else "Safety checks applied"
    )
    outcome_column.markdown("**05 · Outcome**")
    outcome_column.caption(
        workflow["execution_status"].replace("_", " ").title()
    )

    if workflow["execution_status"] == "awaiting_details":
        st.info("Next step: collect the missing or ambiguous order details.")
    elif workflow["approval_required"]:
        st.info("Next step: an owner must review this request before it can proceed.")
    elif workflow["execution_status"] == "completed":
        st.success("The permitted action was recorded in the local database.")
    elif workflow["execution_status"] == "failed":
        st.error("The workflow did not complete; no successful action is reported.")
    else:
        st.caption("Customer responses shown here are previews and are not sent.")

    st.write("**Extracted data:**")
    extracted_data = workflow["extracted_data"]
    display_fields = (
        ("Customer name", "customer_name"),
        ("Product", "product_name"),
        ("Quantity", "quantity"),
        ("Unit", "unit"),
        ("Delivery date", "delivery_date"),
        ("Delivery time", "delivery_time"),
        ("Delivery address", "delivery_address"),
        ("Advance mentioned (not verified)", "advance_amount"),
        ("Notes", "notes"),
    )
    extracted_rows = [
        {"Field": label, "Value": extracted_data[key]}
        for label, key in display_fields
        if extracted_data.get(key) is not None
    ]
    if extracted_rows:
        st.dataframe(extracted_rows, hide_index=True, use_container_width=True)
    else:
        st.caption("No structured fields were extracted.")
    if extracted_data.get("order_draft") is not None:
        st.write("**Proposed order details:**")
        st.json(extracted_data["order_draft"])
    missing_fields = workflow["missing_fields"]
    st.write(
        "**Missing fields:** "
        + (", ".join(missing_fields) if missing_fields else "None")
    )
    ambiguous_fields = extracted_data.get("ambiguous_fields", [])
    st.write(
        "**Ambiguous fields:** "
        + (", ".join(ambiguous_fields) if ambiguous_fields else "None")
    )
    if workflow["execution_status"] == "awaiting_details":
        st.info(
            "Clarification question: "
            + (workflow["customer_response"] or "Please clarify the missing details.")
        )
    else:
        st.write(
            "**Proposed customer response (not sent):** "
            + (workflow["customer_response"] or "None")
        )
    st.write(
        "**Owner notification:** "
        + (workflow["owner_notification"] or "None")
    )
    st.write("**Approval required:**", workflow["approval_required"])
    if workflow.get("approval_id") is not None:
        st.write("**Pending approval ID:**", workflow["approval_id"])
    st.write("**Safety review flagged:**", workflow.get("safety_flagged", False))
    flags = workflow.get("safety_flags", [])
    st.write(
        "**Safety flags:** " + (", ".join(flags) if flags else "None")
    )
    st.write("**Workflow processing succeeded:**", workflow["success"])
    st.write("**Next action:**", workflow["next_action"])
    st.write("**Provider mode:**", workflow["provider_mode"])


def _render_approval_review(
    workflow: dict[str, object], actor: ActorPrincipal | None
) -> None:
    if not workflow["approval_required"]:
        return
    approval_id = workflow.get("approval_id")
    st.subheader("Owner review")
    if approval_id is None:
        st.info(
            "No approval request was created because the workflow is missing "
            "required verified information."
        )
        return
    if not is_authenticated_owner(actor):
        st.info(
            f"Approval request #{approval_id} is pending. Authenticate on Owner "
            "Approvals to approve or reject it."
        )
        return

    try:
        with SessionLocal() as session:
            pending = get_pending_approvals(session, actor=actor)
    except (ApprovalServiceError, OwnerAuthenticationError, SQLAlchemyError):
        st.error("The pending approval could not be loaded.")
        return
    approval = next((item for item in pending if item.id == approval_id), None)
    if approval is None:
        st.info(
            "This request is no longer pending. Review its final status on Owner Approvals."
        )
        return
    render_approval_decision(
        approval,
        actor,
        notice_key="agent_console_approval_notice",
    )


def render_agent_console() -> None:
    """Render parsing, safety review, and gated workflow outcomes."""
    render_page_header(
        "Intelligence",
        "AI Agent Console",
        "Run multilingual message routing with safety checks. Standard complete "
        "orders may be recorded; restricted actions remain pending owner approval. "
        "This console never sends external messages.",
    )

    demo_mode_enabled = (
        os.getenv("ORDERPILOT_DEMO_MODE", "false").strip().casefold() == "true"
    )
    mode_options = ("Demo Mode",) if demo_mode_enabled else ("Real AI", "Demo Mode")
    mode = st.radio(
        "Parser mode",
        options=mode_options,
        index=0,
        horizontal=True,
        on_change=_clear_agent_workflow,
        help=(
            "Demo Mode uses deterministic local patterns. Real AI sends only the "
            "current message to the configured compatible provider."
        ),
    )
    if demo_mode_enabled:
        st.info("Parser mode: Demo Mode. No external AI credentials are required.")
    else:
        if mode == "Demo Mode":
            st.info("Parser mode: Demo Mode. No external AI credentials are used.")
        else:
            provider = os.getenv(
                "ORDERPILOT_AI_PROVIDER", "openai_compatible"
            ).strip().casefold()
            credentials_present = bool(
                os.getenv("ORDERPILOT_AI_API_KEY", "").strip()
                and os.getenv("ORDERPILOT_AI_MODEL", "").strip()
            )
            if provider not in {"openai_compatible", "openai-compatible"}:
                st.warning(
                    "Real AI mode is selected, but the configured provider is not "
                    "supported. No credential values are displayed."
                )
            elif not credentials_present:
                st.warning(
                    "Real AI mode is selected, but required provider configuration "
                    "is missing. The request will fail safely; no secrets are shown."
                )
            else:
                st.info(
                    "Real AI mode selected · provider configuration is present. "
                    "Connectivity is checked only when a message is submitted."
                )

    owner_actor = st.session_state.get("orderpilot_demo_owner")
    if is_authenticated_owner(owner_actor):
        customers = _load_customers(owner_actor)
        customer_names = {customer.id: customer.name for customer in customers}
        customer_options = [None, *(customer.id for customer in customers)]
        verified_customer_id = st.selectbox(
            "Verified customer context (optional)",
            options=customer_options,
            format_func=lambda customer_id: (
                "No verified customer"
                if customer_id is None
                else customer_names.get(customer_id, "Unknown customer")
            ),
            help=(
                "Only an authenticated owner can select verified identity context. "
                "Names or phone numbers in the message are not used to identify customers."
            ),
            key="agent_console_customer_context",
            on_change=_clear_agent_workflow,
        )
    else:
        verified_customer_id = None
        st.info(
            "Authenticate on Owner Approvals to select a verified customer context. "
            "Unverified messages cannot access private order data."
        )

    sample_names = ("Custom message", *_SAMPLE_MESSAGES.keys())
    if "agent_console_message" not in st.session_state:
        st.session_state["agent_console_message"] = ""
    st.selectbox(
        "Load a documented sample",
        options=sample_names,
        key="agent_console_sample",
        on_change=_load_selected_sample,
    )
    message = st.text_area(
        "Customer's original message",
        key="agent_console_message",
        height=150,
        placeholder="Type a message in English, Tamil, or Tanglish.",
        on_change=_clear_agent_workflow,
    )

    if st.button("Run workflow", type="primary", key="preview_agent_workflow"):
        try:
            with st.spinner("Parsing and validating the message..."):
                with SessionLocal() as session:
                    workflow = process_agent_message(
                        session,
                        message,
                        verified_customer_id=verified_customer_id,
                        demo_mode=(mode == "Demo Mode"),
                    )
        except AgentConsoleProcessingError:
            st.session_state.pop("agent_console_workflow", None)
            st.session_state["agent_console_error"] = (
                "The workflow preview could not access the database."
            )
        else:
            st.session_state.pop("agent_console_error", None)
            st.session_state["agent_console_workflow"] = {
                "original_message": message,
                "workflow": workflow.model_dump(mode="json"),
            }

    if st.button(
        "Simulate Telegram message",
        key="simulate_telegram_message",
        help="Runs a local Demo Mode preview. It does not call Telegram or send a message.",
    ):
        try:
            with SessionLocal() as session:
                simulation = simulate_telegram_message(session, message)
        except SQLAlchemyError:
            st.session_state.pop("telegram_simulation", None)
            st.session_state["telegram_simulation_error"] = (
                "The local Telegram simulation could not access the database."
            )
        else:
            st.session_state.pop("telegram_simulation_error", None)
            st.session_state["telegram_simulation"] = {
                "original_message": message,
                **simulation,
            }

    error = st.session_state.pop("agent_console_error", None)
    if error:
        st.error(error)

    simulation_error = st.session_state.pop("telegram_simulation_error", None)
    if simulation_error:
        st.error(simulation_error)
    simulation = st.session_state.get("telegram_simulation")
    if simulation is not None:
        st.warning(
            "SIMULATED TELEGRAM INPUT · Demo Mode. No Telegram update was received "
            "and no outgoing message was sent."
        )
        st.write("**Simulation mode:**", simulation["mode"])
        st.write("**Delivery status:**", simulation["delivery_status"])
        _render_workflow_result(
            {
                "original_message": simulation["original_message"],
                "workflow": simulation["workflow"],
            }
        )

    result = st.session_state.get("agent_console_workflow")
    if result is not None:
        _render_workflow_result(result)
        _render_approval_review(
            result["workflow"],
            st.session_state.get("orderpilot_demo_owner"),
        )
