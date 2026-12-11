"""Database-backed business dashboard and recent activity."""

import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import plotly.express as px
import streamlit as st
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from automation.time_utils import (
    TimezoneConfigurationError,
    as_business_datetime,
    business_timezone,
    local_day_bounds,
)
from backend.config import owner_pin_is_configured, owner_pin_setup_message
from backend.database import SessionLocal
from backend.models import Approval, AuditLog, Customer, Order, Payment, Product, Reminder
from backend.services.approval_service import (
    ApprovalServiceError,
    get_pending_approvals,
)
from backend.services.audit_service import AuditServiceError, list_audit_events
from backend.services.authorization_service import (
    ActorPrincipal,
    is_authenticated_owner,
    require_owner,
)
from backend.services.order_service import OrderServiceError, get_order_summary
from backend.services.reminder_service import ReminderServiceError, list_reminders
from backend.services.sync_service import (
    GoogleSheetsSyncSummary,
    SyncServiceError,
    get_sync_summary,
)
from integrations.telegram_bot import (
    TelegramConfigurationError,
    load_telegram_config,
)
from frontend.theme import render_page_header

_TERMINAL_ORDER_STATUSES = ("delivered", "cancelled")
_STATUS_LABELS = {
    "new": "New",
    "awaiting_details": "Awaiting details",
    "awaiting_approval": "Awaiting approval",
    "confirmed": "Confirmed",
    "in_preparation": "In preparation",
    "ready": "Ready",
    "delivered": "Completed",
    "cancelled": "Cancelled",
}


class DashboardDataError(RuntimeError):
    """Raised when dashboard data cannot be loaded safely."""


@dataclass(frozen=True)
class DashboardData:
    total_orders: int
    orders_received_today: int
    pending_orders: int
    completed_orders: int
    cancelled_orders: int
    total_order_value: Decimal
    verified_payments_received: Decimal
    outstanding_balance: Decimal
    pending_owner_approvals: int
    active_customers: int
    orders_over_time: list[dict[str, Any]]
    status_distribution: list[dict[str, Any]]
    revenue_vs_outstanding: list[dict[str, Any]]
    top_products: list[dict[str, Any]]
    recent_orders: list[dict[str, Any]]
    pending_approvals: list[dict[str, Any]]
    upcoming_deliveries: list[dict[str, Any]]
    recent_audit_activities: list[dict[str, Any]]
    pending_reminders: list[dict[str, Any]]
    failed_reminders: list[dict[str, Any]]
    owner_activity_available: bool
    low_stock_products: list[dict[str, Any]] | None
    google_sheets: GoogleSheetsSyncSummary


def _money(value: Decimal | int | float | None) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _as_business_date(value: datetime, timezone_value: ZoneInfo) -> date:
    aware_value = (
        value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    )
    return aware_value.astimezone(timezone_value).date()


def _reminder_row(reminder: Reminder) -> dict[str, Any]:
    return {
        "order_number": reminder.order.order_number,
        "type": reminder.reminder_type.replace("_", " ").title(),
        "status": reminder.delivery_status,
        "attempts": reminder.attempt_count,
        "failure_reason": reminder.failure_reason,
    }


def load_dashboard_data(
    session: Session,
    *,
    start_date: date,
    end_date: date,
    actor: ActorPrincipal | None = None,
    today: date | None = None,
) -> DashboardData:
    """Read current business metrics and selected-period chart data."""
    require_owner(actor)
    if start_date > end_date:
        raise ValueError("The dashboard start date must not be after the end date.")

    timezone_value = business_timezone()
    business_today = today or as_business_datetime(None, timezone_value).date()
    selected_start, _ = local_day_bounds(start_date, timezone_value)
    _, selected_end = local_day_bounds(end_date, timezone_value)
    selected_orders = (
        Order.created_at >= selected_start,
        Order.created_at < selected_end,
    )
    active_orders = Order.order_status.not_in(_TERMINAL_ORDER_STATUSES)

    try:
        order_summary = get_order_summary(
            session, actor=actor, today=business_today
        )
        verified_payments_received = _money(
            session.scalar(
                select(func.sum(Payment.amount)).where(
                    Payment.payment_status == "completed"
                )
            )
        )
        outstanding_balance = _money(order_summary.outstanding_balance)
        pending_owner_approvals = int(
            session.scalar(
                select(func.count(Approval.id)).where(
                    Approval.approval_status == "pending"
                )
            )
            or 0
        )
        active_customers = int(
            session.scalar(
                select(func.count(func.distinct(Order.customer_id))).where(
                    active_orders
                )
            )
            or 0
        )
        google_sheets = get_sync_summary(session)

        selected_order_dates = session.scalars(
            select(Order.created_at).where(*selected_orders)
        ).all()
        orders_by_date: dict[date, int] = {}
        for created_at in selected_order_dates:
            local_date = _as_business_date(created_at, timezone_value)
            orders_by_date[local_date] = orders_by_date.get(local_date, 0) + 1
        orders_over_time = [
            {"date": key.isoformat(), "orders": count}
            for key, count in sorted(orders_by_date.items())
        ]

        selected_status_rows = session.execute(
            select(Order.order_status, func.count(Order.id))
            .where(*selected_orders)
            .group_by(Order.order_status)
        ).all()
        status_distribution = [
            {
                "status": _STATUS_LABELS.get(status, status.replace("_", " ").title()),
                "orders": int(count),
            }
            for status, count in selected_status_rows
        ]

        selected_payments = session.execute(
            select(Payment.created_at, Payment.amount).where(
                Payment.payment_status == "completed",
                Payment.created_at >= selected_start,
                Payment.created_at < selected_end,
            )
        ).all()
        selected_verified_collections = _money(
            sum((Decimal(str(amount)) for _, amount in selected_payments), Decimal("0"))
        )
        selected_outstanding = _money(
            session.scalar(
                select(func.sum(Order.balance_amount)).where(
                    *selected_orders,
                    Order.order_status != "cancelled",
                    Order.payment_status != "refunded",
                    Order.balance_amount > 0,
                )
            )
        )
        revenue_vs_outstanding = [
            {
                "measure": "Verified payments received in selected dates",
                "amount": float(selected_verified_collections),
            },
            {
                "measure": "Current outstanding on orders placed in selected dates",
                "amount": float(selected_outstanding),
            },
        ]

        top_product_rows = session.execute(
            select(Product.name, func.count(Order.id).label("order_count"))
            .join(Order, Order.product_id == Product.id)
            .where(*selected_orders, Order.order_status != "cancelled")
            .group_by(Product.id, Product.name)
            .order_by(func.count(Order.id).desc(), Product.name)
            .limit(5)
        ).all()
        top_products = [
            {"product": name, "orders": int(count)}
            for name, count in top_product_rows
        ]

        recent_order_rows = session.scalars(
            select(Order)
            .options(joinedload(Order.product))
            .order_by(Order.created_at.desc(), Order.id.desc())
            .limit(5)
        ).unique().all()
        recent_orders = [
            {
                "order_number": order.order_number,
                "product": order.product.name,
                "quantity": f"{order.quantity:g} {order.unit}",
                "status": _STATUS_LABELS.get(
                    order.order_status, order.order_status.replace("_", " ").title()
                ),
                "delivery_date": (
                    order.delivery_date.isoformat() if order.delivery_date else "—"
                ),
                "order_value": f"₹{order.total_amount:,.2f}",
            }
            for order in recent_order_rows
        ]

        upcoming_end = business_today + timedelta(days=7)
        upcoming_rows = session.scalars(
            select(Order)
            .options(joinedload(Order.product))
            .where(
                Order.delivery_date >= business_today,
                Order.delivery_date <= upcoming_end,
                active_orders,
            )
            .order_by(Order.delivery_date, Order.delivery_time, Order.id)
            .limit(50)
        ).unique().all()
        upcoming_deliveries = [
            {
                "order_number": order.order_number,
                "product": order.product.name,
                "quantity": f"{order.quantity:g} {order.unit}",
                "delivery_date": order.delivery_date.isoformat(),
                "delivery_time": (
                    order.delivery_time.strftime("%H:%M")
                    if order.delivery_time
                    else "Not set"
                ),
                "status": _STATUS_LABELS.get(
                    order.order_status, order.order_status.replace("_", " ").title()
                ),
            }
            for order in upcoming_rows
            if order.delivery_date is not None
        ]

        owner_activity_available = is_authenticated_owner(actor)
        pending_approvals: list[dict[str, Any]] = []
        recent_audit_activities: list[dict[str, Any]] = []
        pending_reminders: list[dict[str, Any]] = []
        failed_reminders: list[dict[str, Any]] = []
        if owner_activity_available and actor is not None:
            owner_approvals = get_pending_approvals(session, actor=actor)
            pending_approvals = [
                {
                    "id": item.id,
                    "action": item.action_type.replace("_", " ").title(),
                    "order_id": item.order_id or "—",
                    "requested_at": item.created_at,
                }
                for item in owner_approvals[:5]
            ]
            audit_rows = list_audit_events(session, actor=actor, limit=5)
            recent_audit_activities = [
                {
                    "timestamp": item.created_at,
                    "event": item.event_type.replace("_", " ").title(),
                    "entity": f"{item.entity_type}:{item.entity_id}",
                    "action": item.action,
                    "result": item.result,
                }
                for item in audit_rows
            ]
            pending_rows = list_reminders(
                session, actor=actor, status="scheduled", limit=5
            )
            failed_rows = list_reminders(
                session, actor=actor, status="failed", limit=5
            )
            pending_reminders = [
                _reminder_row(item)
                for item in pending_rows
                if item.delivery_status in {"pending", "retry", "sending"}
            ]
            failed_reminders = [_reminder_row(item) for item in failed_rows]
    except (
        SQLAlchemyError,
        OrderServiceError,
        ApprovalServiceError,
        AuditServiceError,
        ReminderServiceError,
        SyncServiceError,
    ) as exc:
        raise DashboardDataError(
            "Dashboard records could not be loaded safely."
        ) from exc

    status_distribution.sort(key=lambda item: item["status"])

    return DashboardData(
        total_orders=order_summary.total_orders,
        orders_received_today=order_summary.today_orders,
        pending_orders=order_summary.pending_orders,
        completed_orders=order_summary.completed_orders,
        cancelled_orders=order_summary.cancelled_orders,
        total_order_value=_money(order_summary.total_order_value),
        verified_payments_received=verified_payments_received,
        outstanding_balance=outstanding_balance,
        pending_owner_approvals=pending_owner_approvals,
        active_customers=active_customers,
        orders_over_time=orders_over_time,
        status_distribution=status_distribution,
        revenue_vs_outstanding=revenue_vs_outstanding,
        top_products=top_products,
        recent_orders=recent_orders,
        pending_approvals=pending_approvals,
        upcoming_deliveries=upcoming_deliveries,
        recent_audit_activities=recent_audit_activities,
        pending_reminders=pending_reminders,
        failed_reminders=failed_reminders,
        owner_activity_available=owner_activity_available,
        low_stock_products=(
            []
            if hasattr(Product, "stock_quantity")
            else None
        ),
        google_sheets=google_sheets,
    )


def _render_chart_section(data: DashboardData, start_date: date, end_date: date) -> None:
    st.subheader("Business trends")
    st.caption(
        f"Chart date range: {start_date:%b %d, %Y} – {end_date:%b %d, %Y}. "
        "Financial comparison uses verified payment dates and current balances "
        "on orders placed in this range."
    )
    left, right = st.columns(2)
    with left:
        st.markdown("**Orders over time**")
        if data.orders_over_time:
            figure = px.line(
                data.orders_over_time,
                x="date",
                y="orders",
                markers=True,
                labels={"date": "Business date", "orders": "Orders"},
                template="plotly_white",
                color_discrete_sequence=["#2563eb"],
            )
            figure.update_layout(margin=dict(l=10, r=10, t=10, b=10))
            st.plotly_chart(figure, use_container_width=True)
        else:
            st.info("No orders were received in this date range.")
    with right:
        st.markdown("**Order status distribution**")
        if data.status_distribution:
            figure = px.pie(
                data.status_distribution,
                names="status",
                values="orders",
                hole=0.45,
                template="plotly_white",
                color_discrete_sequence=[
                    "#2563eb",
                    "#22b8cf",
                    "#14b8a6",
                    "#f59e0b",
                    "#ef4444",
                ],
            )
            figure.update_layout(margin=dict(l=10, r=10, t=10, b=10))
            st.plotly_chart(figure, use_container_width=True)
        else:
            st.info("There are no order statuses to chart for this date range.")

    left, right = st.columns(2)
    with left:
        st.markdown("**Verified payments vs outstanding balance**")
        if any(item["amount"] > 0 for item in data.revenue_vs_outstanding):
            figure = px.bar(
                data.revenue_vs_outstanding,
                x="measure",
                y="amount",
                labels={"measure": "", "amount": "Amount (₹)"},
                text_auto=".2s",
                template="plotly_white",
                color_discrete_sequence=["#2563eb"],
            )
            figure.update_layout(
                margin=dict(l=10, r=10, t=10, b=10),
                showlegend=False,
            )
            st.plotly_chart(figure, use_container_width=True)
        else:
            st.info("No payment or outstanding balance activity is recorded here.")
    with right:
        st.markdown("**Most frequently ordered products**")
        if data.top_products:
            figure = px.bar(
                data.top_products,
                x="orders",
                y="product",
                orientation="h",
                labels={"orders": "Non-cancelled orders", "product": ""},
                template="plotly_white",
                color_discrete_sequence=["#22b8cf"],
            )
            figure.update_layout(margin=dict(l=10, r=10, t=10, b=10))
            st.plotly_chart(figure, use_container_width=True)
        else:
            st.info("No non-cancelled product orders were recorded in this range.")


def _render_activity(data: DashboardData) -> None:
    st.subheader("Recent activity")
    if not data.owner_activity_available:
        st.info(
            "Authenticate through Owner Approvals to view pending approval details, "
            "audit activity, and reminder status."
        )

    order_column, delivery_column = st.columns(2)
    with order_column:
        st.markdown("**Recent orders**")
        if data.recent_orders:
            st.dataframe(data.recent_orders, hide_index=True, use_container_width=True)
        else:
            st.caption("No orders have been recorded.")
    with delivery_column:
        st.markdown("**Upcoming deliveries · next 7 days**")
        if data.upcoming_deliveries:
            st.dataframe(
                data.upcoming_deliveries,
                hide_index=True,
                use_container_width=True,
            )
        else:
            st.caption("No upcoming deliveries are scheduled.")

    if data.owner_activity_available:
        approval_column, audit_column = st.columns(2)
        with approval_column:
            st.markdown("**Pending approvals**")
            if data.pending_approvals:
                st.dataframe(
                    data.pending_approvals,
                    hide_index=True,
                    use_container_width=True,
                )
            else:
                st.caption("No pending owner approvals.")
        with audit_column:
            st.markdown("**Recent audit activity**")
            if data.recent_audit_activities:
                st.dataframe(
                    data.recent_audit_activities,
                    hide_index=True,
                    use_container_width=True,
                )
            else:
                st.caption("No audit events have been recorded.")

        reminder_column, failure_column = st.columns(2)
        with reminder_column:
            st.markdown("**Pending reminders**")
            if data.pending_reminders:
                st.dataframe(
                    data.pending_reminders,
                    hide_index=True,
                    use_container_width=True,
                )
            else:
                st.caption("No pending reminders.")
        with failure_column:
            st.markdown("**Failed reminders**")
            if data.failed_reminders:
                st.dataframe(
                    data.failed_reminders,
                    hide_index=True,
                    use_container_width=True,
                )
            else:
                st.caption("No failed reminders.")


def render_dashboard() -> None:
    """Render the live business dashboard using persisted application records."""
    render_page_header(
        "Overview",
        "Business Dashboard",
        "A live view of persisted orders, verified payments, deliveries, and "
        "owner-reviewed activity.",
    )
    actor = st.session_state.get("orderpilot_demo_owner")
    if not is_authenticated_owner(actor):
        if owner_pin_is_configured():
            st.info("Authenticate on Owner Approvals to access business records.")
        else:
            st.warning(owner_pin_setup_message())
        return
    try:
        timezone_value = business_timezone()
    except TimezoneConfigurationError:
        st.error("The configured business timezone is invalid.")
        return
    today = as_business_datetime(None, timezone_value).date()
    default_start = today - timedelta(days=29)
    selected_range = st.date_input(
        "Analytics date range",
        value=(default_start, today),
        max_value=today,
        help="The range filters charts and product trends. Top-level totals are current all-time values.",
        key="dashboard_date_range",
    )
    if isinstance(selected_range, tuple):
        start_date, end_date = selected_range
        if end_date is None:
            st.info("Select an end date to view the dashboard.")
            return
    else:
        start_date = end_date = selected_range

    try:
        with SessionLocal() as session:
            data = load_dashboard_data(
                session,
                start_date=start_date,
                end_date=end_date,
                actor=actor,
                today=today,
            )
    except DashboardDataError:
        st.error("Dashboard data could not be loaded. Please retry.")
        return

    st.caption(
        "Verified collections are completed payment records; order value and "
        "outstanding balance are separate measures."
    )
    metric_values = (
        ("Orders received", data.total_orders, "All persisted orders."),
        ("Received today", data.orders_received_today, None),
        ("Pending orders", data.pending_orders, None),
        ("Completed orders", data.completed_orders, None),
        ("Verified payments", f"₹{data.verified_payments_received:,.2f}", None),
        ("Outstanding balance", f"₹{data.outstanding_balance:,.2f}", None),
        ("Pending approvals", data.pending_owner_approvals, None),
        ("Upcoming deliveries", len(data.upcoming_deliveries), None),
        ("Total order value", f"₹{data.total_order_value:,.2f}", None),
        ("Cancelled orders", data.cancelled_orders, None),
        (
            "Active customers",
            data.active_customers,
            "Customers with an order that is not delivered or cancelled.",
        ),
    )
    for offset in range(0, len(metric_values), 4):
        row = metric_values[offset : offset + 4]
        columns = st.columns(min(4, len(row)))
        for column, (label, value, help_text) in zip(columns, row):
            column.metric(label, value, help=help_text)

    st.subheader("Integration status")
    try:
        telegram_config = load_telegram_config(require_enabled=False)
    except TelegramConfigurationError:
        telegram_status = "Invalid configuration"
        telegram_help = "Telegram settings need correction; no token is shown."
    else:
        if telegram_config.enabled and telegram_config.configured:
            telegram_status = "Configured · not verified"
        elif telegram_config.enabled:
            telegram_status = "Enabled · incomplete configuration"
        elif telegram_config.configured:
            telegram_status = "Configured · disabled"
        else:
            telegram_status = "Disabled · not configured"
        telegram_help = (
            "Configuration status only; this dashboard does not test the Bot API."
        )
    status_columns = st.columns(3)
    status_columns[0].metric(
        "Application mode",
        (
            "Demo Mode"
            if os.getenv("ORDERPILOT_DEMO_MODE", "false").strip().lower() == "true"
            else "Provider selected per request"
        ),
    )
    status_columns[1].metric(
        "Google Sheets",
        data.google_sheets.connection_status,
        help="Connected is shown only after a successful API verification.",
    )
    status_columns[2].metric(
        "Telegram",
        telegram_status,
        help=telegram_help,
    )

    st.subheader("Google Sheets synchronization")
    sheets_metrics = st.columns(4)
    sheets_metrics[0].metric("Connection", data.google_sheets.connection_status)
    sheets_metrics[1].metric(
        "Pending synchronization", data.google_sheets.pending_count
    )
    sheets_metrics[2].metric(
        "Failed synchronization", data.google_sheets.failed_count
    )
    sheets_metrics[3].metric(
        "Last successful sync",
        (
            data.google_sheets.last_success_at.strftime("%Y-%m-%d %H:%M UTC")
            if data.google_sheets.last_success_at
            else "Never"
        ),
    )

    if data.low_stock_products is None:
        st.caption("Inventory quantities are not tracked in the current database.")
    elif data.low_stock_products:
        st.subheader("Low-stock products")
        st.dataframe(
            data.low_stock_products,
            hide_index=True,
            use_container_width=True,
        )
    else:
        st.caption("No products are currently below the configured stock threshold.")

    _render_chart_section(data, start_date, end_date)
    _render_activity(data)
