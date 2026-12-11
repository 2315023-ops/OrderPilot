"""Owner-authenticated approval queue and safety settings page."""

import json
from decimal import Decimal

import streamlit as st

from backend.config import owner_pin_is_configured, owner_pin_setup_message
from backend.database import SessionLocal
from backend.models import Approval
from backend.services.approval_service import (
    ApprovalServiceError,
    approve_approval,
    get_approval_history,
    get_pending_approvals,
    reject_approval,
)
from backend.services.audit_service import AuditServiceError, list_audit_events
from backend.services.authorization_service import (
    OWNER_PIN_ENV,
    ActorPrincipal,
    OwnerAuthenticationError,
    SafetyConfigurationError,
    authenticate_demo_owner,
    get_safety_settings,
    is_authenticated_owner,
    update_safety_settings,
)
from frontend.theme import render_page_header

_OWNER_STATE_KEY = "orderpilot_demo_owner"


def _request_details(approval: Approval) -> dict[str, object]:
    try:
        value = json.loads(approval.request_details or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _render_request_summary(approval: Approval) -> None:
    details = _request_details(approval)
    if approval.action_type in {
        "normal_order_creation",
        "high_value_order_creation",
    }:
        st.write(
            "**Order total requested:**",
            details.get("expected_total_amount", "Not supplied"),
        )
        order_details = details.get("order")
        if not isinstance(order_details, dict):
            order_details = details
        if isinstance(order_details, dict):
            st.write(
                "**Customer / product IDs:**",
                f"{order_details.get('customer_id', '—')} / "
                f"{order_details.get('product_id', '—')}",
            )
            st.write(
                "**Quantity:**",
                order_details.get("quantity", "Not supplied"),
            )
            st.write(
                "**Delivery address:**",
                order_details.get("delivery_address", "Not supplied"),
            )
    elif approval.action_type == "order_cancellation":
        st.write("**Related order ID:**", approval.order_id or "Not supplied")
        st.write("**Requested reason:**", details.get("reason", "Not supplied"))
    elif approval.action_type == "payment_confirmation":
        st.write("**Related order ID:**", details.get("order_id", "Not supplied"))
        st.write("**Amount:**", details.get("amount", "Not supplied"))
        st.write("**Payment method:**", details.get("payment_method", "Not supplied"))
    elif approval.action_type == "discount_or_price_modification":
        product = details.get("product")
        if isinstance(product, dict):
            st.write("**Product:**", product.get("name", "Not supplied"))
            st.write("**Requested price:**", product.get("price", "Not supplied"))
        st.write("**Operation:**", details.get("operation", "Not supplied"))
    else:
        st.write("**Requested change:**", details)
    st.write("**Reason:**", approval.reason or "Not supplied")
    st.caption(
        f"Requested by {approval.requested_by} ({approval.requested_by_role}); "
        f"expires {approval.expires_at or 'not set'}."
    )


def render_approval_decision(
    approval: Approval,
    actor: ActorPrincipal,
    *,
    notice_key: str = "approvals_notice",
) -> None:
    """Render the existing owner-authenticated approval decision controls."""
    with st.expander(
        f"#{approval.id} · {approval.action_type.replace('_', ' ').title()}",
        expanded=True,
    ):
        _render_request_summary(approval)
        approve_column, reject_column = st.columns(2)
        with approve_column:
            with st.form(f"approve_request_{approval.id}"):
                decision_reason = st.text_input(
                    "Approval reason",
                    key=f"approval_reason_{approval.id}",
                )
                payment_verified = False
                if approval.action_type == "payment_confirmation":
                    payment_verified = st.checkbox(
                        "I personally verified payment evidence",
                        key=f"payment_evidence_{approval.id}",
                        help=(
                            "No provider is connected. Confirm only after checking "
                            "business-held evidence outside this app."
                        ),
                    )
                submitted = st.form_submit_button("Approve and execute")
            if submitted:
                try:
                    with SessionLocal() as session:
                        result = approve_approval(
                            session,
                            approval.id,
                            actor=actor,
                            decision_reason=decision_reason,
                            payment_evidence_verified=payment_verified,
                        )
                except (
                    ApprovalServiceError,
                    OwnerAuthenticationError,
                    ValueError,
                ) as exc:
                    st.error(str(exc))
                else:
                    if result.success:
                        st.success(result.message)
                    else:
                        st.error(result.message)
                    st.session_state[notice_key] = (
                        "success" if result.success else "error",
                        result.message,
                    )
                    st.rerun()
        with reject_column:
            with st.form(f"reject_request_{approval.id}"):
                rejection_reason = st.text_input(
                    "Rejection reason (optional)",
                    key=f"rejection_reason_{approval.id}",
                )
                rejected = st.form_submit_button("Reject")
            if rejected:
                try:
                    with SessionLocal() as session:
                        reject_approval(
                            session,
                            approval.id,
                            actor=actor,
                            rejection_reason=rejection_reason or None,
                        )
                except (
                    ApprovalServiceError,
                    OwnerAuthenticationError,
                    ValueError,
                ) as exc:
                    st.error(str(exc))
                else:
                    st.session_state[notice_key] = (
                        "success",
                        f"Approval request #{approval.id} rejected; no action was executed.",
                    )
                    st.rerun()


def _render_safety_settings(actor: ActorPrincipal) -> None:
    st.subheader("Business safety rules")
    try:
        with SessionLocal() as session:
            settings = get_safety_settings(session)
    except (SafetyConfigurationError, ValueError):
        st.error("Safety settings are invalid. An owner must correct them.")
        return

    with st.form("business_safety_settings"):
        high_value_threshold = st.number_input(
            "High-value order threshold (₹)",
            min_value=0.01,
            value=float(settings.high_value_order_threshold),
            step=100.0,
            format="%.2f",
        )
        max_discount = st.number_input(
            "Maximum permitted discount (%)",
            min_value=0.0,
            max_value=100.0,
            value=float(settings.max_discount_percent),
            step=0.5,
            format="%.2f",
        )
        reason = st.text_input("Reason for settings change")
        submitted = st.form_submit_button("Save safety settings")
    if submitted:
        try:
            with SessionLocal() as session:
                updated = update_safety_settings(
                    session,
                    actor,
                    high_value_order_threshold=Decimal(str(high_value_threshold)),
                    max_discount_percent=Decimal(str(max_discount)),
                    reason=reason,
                )
        except (OwnerAuthenticationError, SafetyConfigurationError, ValueError) as exc:
            st.error(str(exc))
        else:
            st.success(
                "Safety settings saved: high-value threshold "
                f"₹{updated.high_value_order_threshold:.2f}; maximum discount "
                f"{updated.max_discount_percent:.2f}%."
            )
            st.rerun()


def _render_history(actor: ActorPrincipal) -> None:
    st.subheader("Approval and audit history")
    try:
        with SessionLocal() as session:
            approvals = get_approval_history(session, actor=actor, limit=100)
            audit_events = list_audit_events(session, actor=actor, limit=100)
    except (ApprovalServiceError, AuditServiceError, OwnerAuthenticationError) as exc:
        st.error(str(exc))
        return

    if approvals:
        st.dataframe(
            [
                {
                    "ID": item.id,
                    "Action": item.action_type,
                    "Status": item.approval_status,
                    "Requested by": item.requested_by,
                    "Decided by": item.decided_by or "—",
                    "Execution": item.execution_result or "—",
                    "Processed": item.processed_at,
                }
                for item in approvals
            ],
            hide_index=True,
            use_container_width=True,
        )
    else:
        st.info("No approval requests have been recorded.")

    if audit_events:
        st.markdown("#### Audit events")
        st.dataframe(
            [
                {
                    "Timestamp": item.created_at,
                    "Event": item.event_type,
                    "Entity": f"{item.entity_type}:{item.entity_id}",
                    "Action": item.action,
                    "Result": item.result,
                    "Actor": item.actor_id or "—",
                    "Role": item.actor_role or "—",
                    "Approval": item.approval_status or "—",
                    "Approver": item.approver_id or "—",
                    "Error category": item.error_category or "—",
                }
                for item in audit_events
            ],
            hide_index=True,
            use_container_width=True,
        )


def render_approvals_page() -> None:
    """Render the local demo-owner login, pending approvals, and history."""
    render_page_header(
        "Governance",
        "Owner Approvals",
        "Local demo authentication only. Configure a unique "
        f"{OWNER_PIN_ENV} value in your private .env file. This is not production authentication.",
    )

    actor = st.session_state.get(_OWNER_STATE_KEY)
    if not is_authenticated_owner(actor):
        if not owner_pin_is_configured():
            st.warning(owner_pin_setup_message())
            st.code(
                "Copy-Item .env.example .env\n"
                "# Then set ORDERPILOT_DEMO_OWNER_PIN in .env",
                language="powershell",
            )
            return
        with st.form("demo_owner_login"):
            pin = st.text_input("Local demo-owner PIN", type="password")
            submitted = st.form_submit_button("Authenticate owner")
        if submitted:
            try:
                st.session_state[_OWNER_STATE_KEY] = authenticate_demo_owner(pin)
            except OwnerAuthenticationError:
                st.error("Owner authentication failed.")
            else:
                st.rerun()
        return

    if st.button("Log out owner"):
        st.session_state.pop(_OWNER_STATE_KEY, None)
        st.rerun()

    notice = st.session_state.pop("approvals_notice", None)
    if notice:
        level, message = notice
        if level == "success":
            st.success(message)
        else:
            st.error(message)

    _render_safety_settings(actor)
    st.divider()
    st.subheader("Pending approval requests")
    try:
        with SessionLocal() as session:
            pending = get_pending_approvals(session, actor=actor)
    except (ApprovalServiceError, OwnerAuthenticationError) as exc:
        st.error(str(exc))
        return
    if not pending:
        st.info("There are no pending approvals.")
    else:
        for approval in pending:
            render_approval_decision(approval, actor)
    st.divider()
    _render_history(actor)
