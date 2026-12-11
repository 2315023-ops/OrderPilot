"""Telegram integration status, controls, and verified identity-link review."""

import os

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from backend.config import owner_pin_is_configured
from backend.database import SessionLocal
from backend.services.authorization_service import (
    OWNER_PIN_ENV,
    ActorPrincipal,
    OwnerAuthenticationError,
    authenticate_demo_owner,
    is_authenticated_owner,
)
from backend.services.customer_service import get_all_customers
from integrations.telegram_bot import (
    TelegramConfigurationError,
    TelegramIdentityError,
    get_last_telegram_message,
    link_telegram_identity,
    list_pending_telegram_links,
    load_telegram_config,
    reject_telegram_identity_link,
    start_telegram_polling,
    stop_telegram_polling,
    test_telegram_connection,
    telegram_polling_status,
)
from frontend.theme import render_page_header

_OWNER_STATE_KEY = "orderpilot_demo_owner"


def _owner_login() -> ActorPrincipal | None:
    actor = st.session_state.get(_OWNER_STATE_KEY)
    if is_authenticated_owner(actor):
        return actor
    if not owner_pin_is_configured():
        st.info(
            "Owner-only Telegram controls and identity linking require the local "
            f"demo-owner PIN configured with {OWNER_PIN_ENV}."
        )
        return None
    with st.form("telegram_owner_login"):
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


def _render_identity_requests(actor: ActorPrincipal) -> None:
    st.subheader("Pending Telegram identity links")
    try:
        with SessionLocal() as session:
            requests = list_pending_telegram_links(session, actor=actor)
            customers = get_all_customers(session, actor=actor)
    except (TelegramIdentityError, OwnerAuthenticationError, SQLAlchemyError):
        st.error("Telegram identity requests could not be loaded.")
        return
    if not requests:
        st.info("There are no pending Telegram identity requests.")
        return

    customer_names = {customer.id: customer.name for customer in customers}
    for request in requests:
        with st.expander(
            f"Telegram user {request.telegram_user_id} · private chat",
            expanded=True,
        ):
            st.caption(
                "Do not link based on a name, username, phone number, or claim in "
                "Telegram. Verify the person's identity independently first."
            )
            if not customers:
                st.warning("Create a customer profile before linking this account.")
                continue
            customer_id = st.selectbox(
                "Customer profile",
                options=[customer.id for customer in customers],
                format_func=lambda value: (
                    f"{customer_names.get(value, 'Unknown customer')} (ID {value})"
                ),
                key=f"telegram_link_customer_{request.id}",
            )
            verified = st.checkbox(
                "I independently verified this person's identity",
                key=f"telegram_link_verified_{request.id}",
            )
            link_col, reject_col = st.columns(2)
            with link_col:
                if st.button(
                    "Link verified customer",
                    key=f"telegram_link_accept_{request.id}",
                    disabled=not verified,
                ):
                    try:
                        with SessionLocal() as session:
                            link_telegram_identity(
                                session,
                                telegram_user_id=request.telegram_user_id,
                                customer_id=customer_id,
                                actor=actor,
                                identity_verified_out_of_band=verified,
                            )
                    except (TelegramIdentityError, OwnerAuthenticationError) as exc:
                        st.error(str(exc))
                    else:
                        st.success("Telegram account linked to the verified profile.")
                        st.rerun()
            with reject_col:
                with st.form(f"telegram_link_reject_form_{request.id}"):
                    reason = st.text_input(
                        "Rejection reason (optional)",
                        key=f"telegram_link_reject_reason_{request.id}",
                    )
                    rejected = st.form_submit_button("Reject link request")
                if rejected:
                    try:
                        with SessionLocal() as session:
                            reject_telegram_identity_link(
                                session,
                                telegram_user_id=request.telegram_user_id,
                                actor=actor,
                                reason=reason or None,
                            )
                    except (TelegramIdentityError, OwnerAuthenticationError) as exc:
                        st.error(str(exc))
                    else:
                        st.success("Identity-link request rejected.")
                        st.rerun()


def render_telegram_page() -> None:
    """Render a secret-free integration status and owner-controlled polling page."""
    render_page_header(
        "Integrations",
        "Telegram Integration",
        "Telegram is optional. Bot tokens are never displayed here. Private "
        "order data is available only after the owner verifies and links an account.",
    )
    notice = st.session_state.pop("telegram_notice", None)
    if notice:
        st.info(notice)
    try:
        config = load_telegram_config(require_enabled=False)
        config_error = None
    except TelegramConfigurationError as exc:
        config = None
        config_error = str(exc)

    if config_error:
        st.error(config_error)
    else:
        status_columns = st.columns(3)
        status_columns[0].metric(
            "Integration",
            "Enabled" if config.enabled else "Disabled",
        )
        status_columns[1].metric(
            "Bot token",
            "Configured" if config.bot_token else "Missing",
        )
        status_columns[2].metric(
            "Owner chat ID",
            "Configured" if config.owner_chat_id else "Missing",
        )
        st.caption("The token value is intentionally never shown.")

    with st.expander("BotFather setup instructions"):
        st.markdown(
            "1. In Telegram, open the official **@BotFather** account and run "
            "`/newbot`.\n"
            "2. Copy the bot token into the private `.env` file as "
            "`TELEGRAM_BOT_TOKEN` (never share or commit it).\n"
            "3. Start a private chat with your bot and send `/start`. Obtain your "
            "private numeric chat ID using a trusted Bot API client or a local "
            "development tool, then set `TELEGRAM_OWNER_CHAT_ID`.\n"
            "4. Set `TELEGRAM_ENABLED=true`, restart OrderPilot, test the connection, "
            "and start polling.\n"
            "5. Independently verify customer identity before linking a Telegram "
            "user to a customer profile."
        )

    actor = _owner_login()
    if actor is not None:
        st.subheader("Connection and polling")
        if st.button(
            "Test bot connection",
            disabled=config is None or config.bot_token is None,
            key="telegram_test_connection",
        ):
            try:
                if config is None:
                    raise TelegramConfigurationError(
                        "Correct Telegram configuration before testing."
                    )
                confirmation = test_telegram_connection(config)
            except (TelegramConfigurationError, RuntimeError) as exc:
                st.error(str(exc))
            else:
                st.success(confirmation)

        status, error = telegram_polling_status()
        st.write("**Polling status:**", status.title())
        if error:
            st.warning(f"Last polling error category: {error}")
        start_col, stop_col = st.columns(2)
        with start_col:
            if st.button(
                "Start polling",
                disabled=(
                    config is None
                    or not config.enabled
                    or not config.configured
                    or status in {"running", "stopping"}
                ),
                key="telegram_start_polling",
            ):
                try:
                    if config is None:
                        raise TelegramConfigurationError(
                            "Correct Telegram configuration before starting."
                        )
                    st.session_state["telegram_notice"] = start_telegram_polling(
                        config, actor=actor
                    )
                    st.rerun()
                except TelegramConfigurationError as exc:
                    st.error(str(exc))
        with stop_col:
            if st.button(
                "Stop polling",
                disabled=status not in {"running", "stopping"},
                key="telegram_stop_polling",
            ):
                st.session_state["telegram_notice"] = stop_telegram_polling(
                    actor=actor
                )
                st.rerun()

        try:
            with SessionLocal() as session:
                latest = get_last_telegram_message(session)
        except SQLAlchemyError:
            st.warning("Latest Telegram message status is unavailable.")
        else:
            st.write(
                "**Last received message:**",
                latest.created_at.isoformat() if latest else "None",
            )
            st.write(
                "**Last processing status:**",
                (
                    f"{latest.processing_status} · reply {latest.delivery_status}"
                    if latest
                    else "No messages received"
                ),
            )
            if latest and latest.error_category:
                st.caption(f"Last error category: {latest.error_category}")
        _render_identity_requests(actor)

