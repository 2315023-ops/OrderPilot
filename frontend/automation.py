"""Owner dashboard for background reminders and daily business summaries."""

import os
from datetime import datetime, timedelta, timezone

import streamlit as st
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from automation.scheduler import get_scheduler_status
from automation.time_utils import (
    TimezoneConfigurationError,
    as_business_datetime,
    business_timezone,
)
from backend.config import owner_pin_is_configured
from backend.database import SessionLocal
from backend.models import Approval, AutomationJobRun, Order
from backend.services.authorization_service import (
    OWNER_PIN_ENV,
    ActorPrincipal,
    OwnerAuthenticationError,
    authenticate_demo_owner,
    is_authenticated_owner,
)
from backend.services.reminder_service import (
    ReminderServiceError,
    get_automation_settings,
    list_reminders,
    preview_reminders,
    reminder_counts,
    run_reminder_check,
    simulate_reminder_preview,
    update_automation_settings,
)
from backend.services.summary_service import (
    DailyBusinessSummary,
    SummaryServiceError,
    generate_and_save_daily_summary,
    get_latest_daily_summary,
)
from integrations.telegram_bot import TelegramConfigurationError, load_telegram_config
from frontend.theme import render_page_header

_OWNER_STATE_KEY = "orderpilot_demo_owner"


def _owner_login() -> ActorPrincipal | None:
    actor = st.session_state.get(_OWNER_STATE_KEY)
    if is_authenticated_owner(actor):
        return actor
    if not owner_pin_is_configured():
        st.info(
            "Automation controls require the local demo-owner PIN configured with "
            f"{OWNER_PIN_ENV}. No production authentication is provided."
        )
        return None
    with st.form("automation_owner_login"):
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


def _next_business_run(settings, timezone_value) -> datetime | None:
    now = datetime.now(timezone_value)
    if not settings.enabled:
        return None
    candidates = []
    for run_time in (settings.reminder_time, settings.summary_time):
        candidate = datetime.combine(now.date(), run_time, tzinfo=timezone_value)
        if candidate <= now:
            candidate += timedelta(days=1)
        candidates.append(candidate)
    return min(candidates)


def _render_summary(summary: DailyBusinessSummary) -> None:
    st.caption(f"Business date: {summary.report_date} · {summary.timezone}")
    metric_data = (
        ("Orders received today", summary.total_orders_received_today),
        ("Tomorrow's deliveries", len(summary.tomorrow_scheduled_deliveries)),
        ("Pending approvals", summary.pending_approval_count),
        ("Outstanding payment orders", summary.orders_with_outstanding_payment),
        ("Advance payments received", f"₹{summary.advance_payments_received_today:,.2f}"),
        ("Completed today", summary.completed_orders_today),
        ("Cancelled today", summary.cancelled_orders_today),
        ("Confirmed order value", f"₹{summary.confirmed_order_value:,.2f}"),
        (
            "Verified payments collected",
            f"₹{summary.verified_payments_collected_today:,.2f}",
        ),
        ("Outstanding balance", f"₹{summary.outstanding_balance:,.2f}"),
        (
            "Complaints requiring owner review",
            summary.complaints_requiring_owner_review,
        ),
        ("Other unresolved requests", summary.other_unresolved_requests),
    )
    for start in range(0, len(metric_data), 3):
        columns = st.columns(3)
        for column, (label, value) in zip(columns, metric_data[start : start + 3]):
            column.metric(label, value)
    if summary.tomorrow_scheduled_deliveries:
        st.dataframe(
            [
                delivery.model_dump(mode="json")
                for delivery in summary.tomorrow_scheduled_deliveries
            ],
            use_container_width=True,
            hide_index=True,
        )


def _load_dashboard_data(actor: ActorPrincipal):
    timezone_value = business_timezone()
    today = as_business_datetime(None, timezone_value).date()
    tomorrow = today + timedelta(days=1)
    with SessionLocal() as session:
        settings = get_automation_settings(session, actor=actor)
        counts = reminder_counts(session, actor=actor)
        pending_reminders = list_reminders(
            session, actor=actor, status="scheduled", limit=20
        )
        sent_reminders = list_reminders(
            session, actor=actor, status="sent", limit=10
        )
        failed_reminders = list_reminders(
            session, actor=actor, status="failed", limit=20
        )
        deliveries = session.scalars(
            select(Order)
            .options(joinedload(Order.product))
            .where(
                Order.delivery_date == tomorrow,
                Order.order_status.not_in(("cancelled", "delivered")),
            )
            .order_by(Order.delivery_time, Order.id)
        ).unique().all()
        overdue = session.scalars(
            select(Order)
            .options(joinedload(Order.product))
            .where(
                Order.delivery_date < today,
                Order.order_status.not_in(("cancelled", "delivered")),
            )
            .order_by(Order.delivery_date, Order.id)
        ).unique().all()
        pending_approval_count = int(
            session.scalar(
                select(func.count(Approval.id)).where(
                    Approval.approval_status == "pending"
                )
            )
            or 0
        )
        latest_run = session.scalar(
            select(AutomationJobRun).order_by(
                AutomationJobRun.started_at.desc(),
                AutomationJobRun.id.desc(),
            )
        )
        latest_summary = get_latest_daily_summary(session, actor=actor)
        scheduler_status = get_scheduler_status(session, actor=actor)
    return (
        settings,
        counts,
        pending_reminders,
        sent_reminders,
        failed_reminders,
        deliveries,
        overdue,
        pending_approval_count,
        latest_run,
        latest_summary,
        scheduler_status,
        timezone_value,
    )


def render_automation_page() -> None:
    """Render owner-only automation controls, previews, and persisted outcomes."""
    render_page_header(
        "Automation",
        "Background Automation",
        "Scheduled work runs in a separate process. Telegram reminders and summaries "
        "remain pending unless the Bot API confirms delivery.",
    )
    actor = _owner_login()
    if actor is None:
        return

    try:
        (
            settings,
            counts,
            pending_reminders,
            sent_reminders,
            failed_reminders,
            deliveries,
            overdue,
            pending_approval_count,
            latest_run,
            latest_summary,
            scheduler_status,
            timezone_value,
        ) = _load_dashboard_data(actor)
    except (
        ReminderServiceError,
        SummaryServiceError,
        OwnerAuthenticationError,
        SQLAlchemyError,
        TimezoneConfigurationError,
    ):
        st.error("Automation dashboard data could not be loaded.")
        return

    status_columns = st.columns(4)
    status_columns[0].metric(
        "Scheduler",
        "Running" if scheduler_status.running else "Stopped / stale",
    )
    status_columns[1].metric(
        "Reminder automation",
        "Enabled" if settings.enabled else "Disabled",
    )
    status_columns[2].metric("Pending reminders", counts["scheduled"])
    status_columns[3].metric("Pending approvals", pending_approval_count)
    if scheduler_status.heartbeat_at:
        st.caption(
            "Last scheduler heartbeat: "
            f"{scheduler_status.heartbeat_at.astimezone(timezone_value).isoformat()}"
        )
    next_run = _next_business_run(settings, timezone_value)
    st.write(
        "**Next configured run:**",
        next_run.isoformat() if next_run else "Automation is disabled.",
    )
    if latest_run is not None:
        run_started = latest_run.started_at
        if run_started.tzinfo is None:
            run_started = run_started.replace(tzinfo=timezone.utc)
        st.write(
            "**Last job:**",
            f"{latest_run.job_name} · {latest_run.run_status} · "
            f"{run_started.astimezone(timezone_value).isoformat()}",
        )
        if latest_run.error_category:
            st.caption(f"Last error category: {latest_run.error_category}")
    else:
        st.caption("No scheduler jobs have run yet.")
    try:
        telegram_config = load_telegram_config(require_enabled=False)
    except TelegramConfigurationError:
        st.warning(
            "Telegram configuration is invalid. No token is shown; outbound "
            "notifications will remain pending."
        )
    else:
        st.caption(
            "Telegram delivery: "
            f"{'enabled' if telegram_config.enabled else 'disabled'} · "
            f"{'credentials configured' if telegram_config.configured else 'credentials missing'}. "
            "This is configuration status only, not a live connection test."
        )

    with st.expander("Automation settings", expanded=True):
        with st.form("automation_settings"):
            enabled = st.checkbox(
                "Enable scheduled reminders and daily summaries",
                value=settings.enabled,
            )
            reminder_time = st.time_input(
                "Daily reminder check",
                value=settings.reminder_time,
                step=timedelta(minutes=5),
            )
            summary_time = st.time_input(
                "Daily summary time",
                value=settings.summary_time,
                step=timedelta(minutes=5),
            )
            quiet_columns = st.columns(2)
            quiet_start = quiet_columns[0].time_input(
                "Quiet hours start",
                value=settings.quiet_start,
                step=timedelta(minutes=5),
            )
            quiet_end = quiet_columns[1].time_input(
                "Quiet hours end",
                value=settings.quiet_end,
                step=timedelta(minutes=5),
            )
            max_per_day = st.number_input(
                "Maximum customer reminders per order per day",
                min_value=1,
                max_value=10,
                value=settings.max_reminders_per_order_per_day,
            )
            max_attempts = st.number_input(
                "Maximum safe delivery attempts",
                min_value=1,
                max_value=5,
                value=settings.max_attempts,
            )
            retry_delay = st.number_input(
                "Retry delay (minutes)",
                min_value=1,
                max_value=1440,
                value=settings.retry_delay_minutes,
            )
            st.caption(f"Business timezone: {settings.timezone_name}")
            save_settings = st.form_submit_button("Save automation settings")
        if save_settings:
            try:
                with SessionLocal() as session:
                    update_automation_settings(
                        session,
                        actor=actor,
                        enabled=enabled,
                        reminder_time=reminder_time,
                        summary_time=summary_time,
                        quiet_start=quiet_start,
                        quiet_end=quiet_end,
                        max_reminders_per_order_per_day=int(max_per_day),
                        max_attempts=int(max_attempts),
                        retry_delay_minutes=int(retry_delay),
                    )
            except (
                ReminderServiceError,
                OwnerAuthenticationError,
                SQLAlchemyError,
                TimezoneConfigurationError,
            ) as exc:
                st.error(str(exc))
            else:
                st.success("Automation settings saved.")
                st.rerun()

    st.subheader("Reminder checks")
    preview_col, run_col, demo_col = st.columns(3)
    with preview_col:
        preview_clicked = st.button("Preview due reminders", key="automation_preview")
    with run_col:
        allow_send = st.checkbox(
            "I authorize Telegram delivery for eligible reminders",
            key="automation_manual_send_authorized",
        )
        run_clicked = st.button(
            "Run reminder check manually",
            disabled=not allow_send,
            key="automation_run_reminders",
        )
    with demo_col:
        demo_clicked = st.button(
            "Show synthetic demo preview",
            key="automation_demo_preview",
        )

    if preview_clicked:
        try:
            with SessionLocal() as session:
                previews = preview_reminders(session, actor=actor)
        except (ReminderServiceError, OwnerAuthenticationError, SQLAlchemyError):
            st.error("Reminder preview could not be generated.")
        else:
            st.session_state["automation_reminder_previews"] = previews
    if "automation_reminder_previews" in st.session_state:
        previews = st.session_state["automation_reminder_previews"]
        if not previews:
            st.info("There are no currently due reminder candidates.")
        for item in previews:
            with st.expander(
                f"{item.order_number} · {item.reminder_type} · "
                f"{'Ready' if item.eligible else 'Deferred'}"
            ):
                if item.amount is not None:
                    st.write(f"Amount: ₹{item.amount:,.2f}")
                st.write(item.reason)
                st.code(item.message)
    if run_clicked:
        try:
            with SessionLocal() as session:
                result = run_reminder_check(session, actor=actor)
        except (ReminderServiceError, OwnerAuthenticationError, SQLAlchemyError):
            st.error("Reminder check failed; no success is reported.")
        else:
            st.info(
                f"Created {result.created}; Telegram-confirmed sends {result.sent}; "
                f"pending {result.pending}; failed {result.failed}; "
                f"cancelled {result.cancelled}."
            )
    if demo_clicked:
        simulation = simulate_reminder_preview()
        st.warning(simulation.reason)
        st.code(simulation.message)

    st.subheader("Reminder status")
    st.write(
        f"Pending: {counts['scheduled']} · Confirmed sent: {counts['sent']} · "
        f"Failed: {counts['failed']}"
    )
    for title, items in (
        ("Pending reminders", pending_reminders),
        ("Recently sent reminders", sent_reminders),
        ("Failed reminders", failed_reminders),
    ):
        with st.expander(title):
            if not items:
                st.caption("None.")
            for item in items:
                st.write(
                    f"{item.order.order_number} · {item.reminder_type} · "
                    f"{item.delivery_channel} · {item.delivery_status} · "
                    f"attempts {item.attempt_count}"
                )
                if item.failure_reason:
                    st.caption(item.failure_reason)

    st.subheader("Delivery attention")
    delivery_column, overdue_column = st.columns(2)
    with delivery_column:
        st.markdown("**Tomorrow's deliveries**")
        if not deliveries:
            st.caption("No deliveries are scheduled for tomorrow.")
        for order in deliveries:
            time_text = (
                f" at {order.delivery_time.strftime('%H:%M')}"
                if order.delivery_time
                else ""
            )
            st.write(
                f"{order.order_number} · {order.product.name} · "
                f"{order.quantity} {order.unit}{time_text}"
            )
    with overdue_column:
        st.markdown("**Overdue orders**")
        if not overdue:
            st.caption("No overdue deliveries.")
        for order in overdue:
            st.write(
                f"{order.order_number} · {order.product.name} · "
                f"due {order.delivery_date}"
            )

    st.subheader("Daily business summary")
    if st.button("Generate today's summary manually", key="automation_generate_summary"):
        try:
            with SessionLocal() as session:
                latest_summary = generate_and_save_daily_summary(
                    session,
                    actor=actor,
                )
        except (SummaryServiceError, OwnerAuthenticationError, SQLAlchemyError):
            st.error("Daily summary could not be generated or saved.")
        else:
            st.success(
                "Summary saved for dashboard preview. No Telegram message was sent."
            )
    if latest_summary is None:
        st.info("No daily summary has been generated yet.")
    else:
        st.caption(
            f"Report date {latest_summary.report_date} · "
            f"Telegram status: {latest_summary.delivery_status}"
        )
        if latest_summary.failure_reason:
            st.caption(f"Delivery note: {latest_summary.failure_reason}")
        try:
            summary = DailyBusinessSummary.model_validate_json(
                latest_summary.summary_json
            )
        except ValueError:
            st.error("The saved summary is invalid and cannot be displayed.")
        else:
            _render_summary(summary)

