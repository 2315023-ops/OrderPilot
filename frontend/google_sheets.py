"""Owner controls and status for optional Google Sheets synchronization."""

import os

import streamlit as st

from backend.config import owner_pin_is_configured
from backend.database import SessionLocal
from backend.services.authorization_service import (
    OWNER_PIN_ENV,
    ActorPrincipal,
    OwnerAuthenticationError,
    authenticate_demo_owner,
    is_authenticated_owner,
)
from backend.services.sync_service import (
    SyncServiceError,
    get_eligible_orders,
    get_sync_history,
    get_sync_summary,
    retry_failed_sync,
    sync_all_eligible_orders,
    sync_order,
    test_google_sheets_connection,
)
from frontend.theme import render_page_header

_OWNER_STATE_KEY = "orderpilot_demo_owner"
_ACTION_NOTICE_KEY = "google_sheets_action_notice"


def _show_action_notice() -> None:
    notice = st.session_state.pop(_ACTION_NOTICE_KEY, None)
    if notice is None:
        return
    level, message = notice
    if level == "success":
        st.success(message)
    elif level == "warning":
        st.warning(message)
    else:
        st.error(message)


def _refresh_with_notice(level: str, message: str) -> None:
    st.session_state[_ACTION_NOTICE_KEY] = (level, message)
    st.rerun()


def _owner_login() -> ActorPrincipal | None:
    actor = st.session_state.get(_OWNER_STATE_KEY)
    if is_authenticated_owner(actor):
        return actor
    if not owner_pin_is_configured():
        st.info(
            "Google Sheets controls require the local demo-owner PIN configured "
            f"with {OWNER_PIN_ENV}. No production authentication is provided."
        )
        return None
    with st.form("google_sheets_owner_login"):
        pin = st.text_input("Local demo-owner PIN", type="password")
        submitted = st.form_submit_button("Authenticate owner")
    if submitted:
        try:
            st.session_state[_OWNER_STATE_KEY] = authenticate_demo_owner(pin)
        except OwnerAuthenticationError:
            st.error("Owner authentication failed.")
        else:
            st.rerun()
    return None


def render_google_sheets_page() -> None:
    """Render actual local synchronization state and guarded owner actions."""
    render_page_header(
        "Integrations",
        "Google Sheets Integration",
        "SQLite remains the source of truth. This optional integration only "
        "exports approved, eligible order fields after an owner requests a sync.",
    )
    _show_action_notice()
    demo_mode = os.getenv("ORDERPILOT_DEMO_MODE", "false").strip().lower() == "true"
    if demo_mode:
        st.warning(
            "Demo Mode is ON. Google Sheets actions are not simulated; any "
            "permitted action below makes a real Google API request."
        )
        demo_external_consent = st.checkbox(
            "I explicitly allow real Google Sheets API requests while Demo Mode is on.",
            value=False,
            key="google_sheets_demo_external_consent",
        )
    else:
        demo_external_consent = True

    try:
        with SessionLocal() as session:
            summary = get_sync_summary(session)
    except SyncServiceError:
        st.error("Google Sheets status could not be loaded from the local database.")
        return

    st.subheader("Integration status")
    metrics = st.columns(4)
    metrics[0].metric("Connection", summary.connection_status)
    metrics[1].metric("Pending synchronization", summary.pending_count)
    metrics[2].metric("Failed synchronization", summary.failed_count)
    last_success = (
        summary.last_success_at.strftime("%Y-%m-%d %H:%M UTC")
        if summary.last_success_at
        else "Never"
    )
    metrics[3].metric("Last successful sync", last_success)
    st.caption(
        "Configuration is reported as connected only after a real metadata check "
        "or a confirmed Google Sheets write. Credentials and file paths are never shown."
    )
    if summary.last_error_category:
        st.warning(f"Last integration error category: {summary.last_error_category}")
    st.caption(
        "Google Sheets data excludes customer name, phone, address, notes, and "
        "credentials. Create a worksheet tab named `Orders` with the documented "
        "column headings, or leave it empty for the integration to initialize."
    )

    actor = _owner_login()
    if actor is None:
        st.info("Authenticate as the owner to test the connection or synchronize orders.")
        return

    action_allowed = summary.configured and demo_external_consent
    if not summary.configured:
        st.info(
            "Not configured. Set GOOGLE_SHEETS_ENABLED=true, "
            "GOOGLE_SHEETS_SPREADSHEET_ID, and GOOGLE_SERVICE_ACCOUNT_FILE "
            "in the private .env file."
        )

    if st.button(
        "Test Google Sheets connection",
        disabled=not action_allowed,
        key="google_sheets_test_connection",
    ):
        try:
            with SessionLocal() as session:
                result = test_google_sheets_connection(session, actor=actor)
        except SyncServiceError:
            st.error("The connection-test result could not be saved.")
        else:
            if result.success:
                _refresh_with_notice("success", result.message)
            else:
                _refresh_with_notice(
                    "error",
                    result.message
                    + (
                        f" (category: {result.error_category})"
                        if result.error_category
                        else ""
                    ),
                )

    try:
        with SessionLocal() as session:
            eligible_orders = get_eligible_orders(session, actor=actor)
            history = get_sync_history(session, actor=actor, limit=50)
    except SyncServiceError:
        st.error("Order eligibility or synchronization history could not be loaded.")
        return

    st.subheader("Manual synchronization")
    if not eligible_orders:
        st.info("There are no eligible orders to synchronize.")
    else:
        selected_order = st.selectbox(
            "Choose an order",
            eligible_orders,
            format_func=lambda order: (
                f"{order.order_number} · {order.product.name} · {order.order_status}"
            ),
            key="google_sheets_order",
        )
        if st.button(
            "Sync selected order",
            disabled=not action_allowed,
            key="google_sheets_sync_one",
        ):
            try:
                with SessionLocal() as session:
                    result = sync_order(session, selected_order.id, actor=actor)
            except SyncServiceError:
                st.error("The synchronization result could not be saved.")
            else:
                level = (
                    "success"
                    if result.success
                    else "warning"
                    if result.status in {"not_configured", "skipped"}
                    else "error"
                )
                _refresh_with_notice(
                    level,
                    f"{result.order_number}: {result.message}",
                )

    all_column, retry_column = st.columns(2)
    with all_column:
        if st.button(
            "Sync all eligible orders",
            disabled=not action_allowed or not eligible_orders,
            key="google_sheets_sync_all",
        ):
            try:
                with SessionLocal() as session:
                    batch = sync_all_eligible_orders(session, actor=actor)
            except SyncServiceError:
                st.error("The synchronization batch could not be completed.")
            else:
                _refresh_with_notice(
                    "success" if batch.failed == 0 else "error",
                    f"Confirmed successful: {batch.succeeded} · "
                    f"Failed: {batch.failed} · Not configured: {batch.pending}",
                )
    with retry_column:
        if st.button(
            "Retry failed synchronizations",
            disabled=not action_allowed or summary.failed_count == 0,
            key="google_sheets_retry",
        ):
            try:
                with SessionLocal() as session:
                    batch = retry_failed_sync(session, actor=actor)
            except SyncServiceError:
                st.error("Failed synchronization records could not be retried.")
            else:
                _refresh_with_notice(
                    "success" if batch.failed == 0 else "error",
                    f"Confirmed successful: {batch.succeeded} · "
                    f"Failed: {batch.failed} · Not configured: {batch.pending}",
                )

    st.subheader("Synchronization history")
    if history:
        st.dataframe(
            [
                {
                    "Timestamp": item.created_at,
                    "Event": item.event_type.replace("_", " ").title(),
                    "Order / integration": item.entity_id,
                    "Result": item.result,
                    "Error category": item.error_category or "—",
                }
                for item in history
            ],
            hide_index=True,
            use_container_width=True,
        )
    else:
        st.info("No Google Sheets connection checks or synchronization attempts yet.")
