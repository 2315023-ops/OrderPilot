"""Streamlit order creation and management page."""

from datetime import date, time
from decimal import Decimal

import streamlit as st
from pydantic import ValidationError

from backend.config import owner_pin_is_configured, owner_pin_setup_message
from backend.database import SessionLocal
from backend.schemas import OrderCreate, OrderUpdate
from backend.services.approval_service import (
    ApprovalServiceError,
    create_approval_request,
)
from backend.services.authorization_service import (
    ActionCategory,
    AuthorizationError,
    SafetyConfigurationError,
    agent_principal,
    get_safety_settings,
    is_authenticated_owner,
)
from backend.services.customer_service import (
    CustomerServiceError,
    get_all_customers,
)
from backend.services.order_service import (
    ORDER_STATUSES,
    STATUS_TRANSITIONS,
    OrderServiceError,
    calculate_order_amounts,
    create_order,
    filter_orders,
    get_order_by_id,
    search_orders,
    update_order,
    update_order_status,
)
from backend.services.product_service import (
    ProductServiceError,
    get_active_products,
    get_all_products,
    get_product_by_id,
)
from frontend.theme import render_page_header

STATUS_LABELS = {
    "new": "New",
    "awaiting_details": "Awaiting Details",
    "awaiting_approval": "Awaiting Approval",
    "confirmed": "Confirmed",
    "in_preparation": "In Preparation",
    "ready": "Ready",
    "delivered": "Delivered",
    "cancelled": "Cancelled",
}


def _show_notice() -> None:
    notice = st.session_state.pop("order_notice", None)
    if notice is not None:
        level, message = notice
        if level == "success":
            st.success(message)
        elif level == "info":
            st.info(message)
        else:
            st.error(message)


def _load_order_form_options(actor):
    try:
        with SessionLocal() as session:
            customers = get_all_customers(session, actor=actor)
            active_products = get_active_products(session)
            all_products = get_all_products(session)
        return customers, active_products, all_products
    except (CustomerServiceError, ProductServiceError) as exc:
        st.error(f"Could not load order form options: {exc}")
        return None


def _create_order_section(customers, products) -> None:
    st.subheader("Create an order")
    if not customers:
        st.info("Add a customer before creating an order.")
        return
    if not products:
        st.info("Add an active product before creating an order.")
        return

    customer_by_id = {customer.id: customer for customer in customers}
    product_by_id = {product.id: product for product in products}
    with st.container(border=True):
        customer_id = st.selectbox(
            "Customer",
            options=list(customer_by_id),
            format_func=lambda value: (
                f"{customer_by_id[value].name}"
                + (
                    f" ({customer_by_id[value].phone})"
                    if customer_by_id[value].phone
                    else ""
                )
            ),
            key="order_create_customer",
        )
        product_id = st.selectbox(
            "Product",
            options=list(product_by_id),
            format_func=lambda value: (
                f"{product_by_id[value].name} — "
                f"{product_by_id[value].price:.2f} per {product_by_id[value].unit}"
            ),
            key="order_create_product",
        )
        product = product_by_id[product_id]
        quantity = st.number_input(
            "Quantity",
            min_value=0.001,
            value=1.0,
            step=0.5,
            format="%.3f",
            key="order_create_quantity",
        )
        estimated_total = calculate_order_amounts(
            Decimal(str(quantity)), product.price
        ).total_amount
        st.write(f"**Unit price:** {product.price:.2f} per {product.unit}")
        st.write(f"**Estimated total:** {estimated_total:.2f}")

        schedule_delivery = st.checkbox(
            "Set a delivery date", key="order_set_delivery_date"
        )
        delivery_date = (
            st.date_input("Delivery date", value=date.today(), key="order_delivery_date")
            if schedule_delivery
            else None
        )
        schedule_time = st.checkbox(
            "Set a delivery time", key="order_set_delivery_time"
        )
        delivery_time = (
            st.time_input(
                "Delivery time",
                value=time(9, 0),
                key="order_delivery_time",
            )
            if schedule_time
            else None
        )
        delivery_address = st.text_area(
            "Delivery address",
            value=customer_by_id[customer_id].address or "",
            key="order_delivery_address",
        )
        st.caption(
            "Payments are submitted separately and require owner verification "
            "before any payment record is created."
        )
        notes = st.text_area("Order notes", key="order_create_notes")

        if st.button("Create order", type="primary", key="create_order_button"):
            try:
                data = OrderCreate(
                    customer_id=customer_id,
                    product_id=product_id,
                    quantity=Decimal(str(quantity)),
                    delivery_date=delivery_date,
                    delivery_time=delivery_time,
                    delivery_address=delivery_address.strip() or None,
                    notes=notes.strip() or None,
                )
                with SessionLocal() as session:
                    settings = get_safety_settings(session)
                    if estimated_total >= settings.high_value_order_threshold:
                        approval = create_approval_request(
                            session,
                            action_type=ActionCategory.HIGH_VALUE_ORDER_CREATION,
                            requested_by=agent_principal("agent:orders-ui"),
                            request_details={
                                "order": data.model_dump(
                                    mode="json", exclude={"advance_amount"}
                                ),
                                "expected_product_price": product.price,
                                "expected_total_amount": estimated_total,
                            },
                            reason="High-value order requires owner approval.",
                            entity_type="order",
                        )
                        notice = (
                            "info",
                            f"Order request #{approval.id} is pending owner approval. "
                            "No order has been created yet.",
                        )
                    else:
                        order = create_order(
                            session,
                            data,
                            actor=agent_principal("agent:orders-ui"),
                        )
                        notice = (
                            "success",
                            f"Order {order.order_number} created.",
                        )
            except (
                ApprovalServiceError,
                AuthorizationError,
                OrderServiceError,
                SafetyConfigurationError,
                ValidationError,
                ValueError,
            ) as exc:
                st.error(f"Could not create order: {exc}")
            else:
                st.session_state["order_notice"] = notice
                st.rerun()


def _render_order_details(order, customers, all_products, actor) -> None:
    st.subheader(f"Order details: {order.order_number}")
    st.write(f"**Customer:** {order.customer.name}")
    st.write(f"**Product:** {order.product.name}")
    st.write(
        f"**Quantity:** {order.quantity.normalize()} {order.unit} "
        f"at {order.unit_price:.2f} each"
    )
    st.write(
        f"**Delivery:** {order.delivery_date or 'Not scheduled'}"
        + (
            f" at {order.delivery_time.strftime('%H:%M')}"
            if order.delivery_time
            else ""
        )
    )
    st.write(f"**Address:** {order.delivery_address or 'Not provided'}")
    st.write(f"**Status:** {STATUS_LABELS.get(order.order_status, order.order_status)}")
    st.write(f"**Payment status:** {order.payment_status.replace('_', ' ').title()}")
    if order.cancellation_reason:
        st.write(f"**Cancellation reason:** {order.cancellation_reason}")
    amount_columns = st.columns(3)
    amount_columns[0].metric("Total", f"{order.total_amount:,.2f}")
    amount_columns[1].metric("Paid", f"{order.paid_amount:,.2f}")
    amount_columns[2].metric("Balance", f"{order.balance_amount:,.2f}")
    if order.notes:
        st.write(f"**Notes:** {order.notes}")

    if order.order_status in ("delivered", "cancelled"):
        st.info("Delivered and cancelled orders are read-only.")
        return

    st.markdown("#### Edit order")
    customer_by_id = {customer.id: customer for customer in customers}
    allowed_products = [
        product
        for product in all_products
        if product.is_active or product.id == order.product_id
    ]
    product_by_id = {product.id: product for product in allowed_products}
    with st.form(f"edit_order_form_{order.id}"):
        edit_customer_id = st.selectbox(
            "Customer",
            options=list(customer_by_id),
            index=list(customer_by_id).index(order.customer_id),
            format_func=lambda value: customer_by_id[value].name,
        )
        product_ids = list(product_by_id)
        edit_product_id = st.selectbox(
            "Product",
            options=product_ids,
            index=product_ids.index(order.product_id),
            format_func=lambda value: (
                f"{product_by_id[value].name}"
                + (" (inactive)" if not product_by_id[value].is_active else "")
            ),
        )
        edit_quantity = st.number_input(
            "Quantity",
            min_value=0.001,
            value=float(order.quantity),
            step=0.5,
            format="%.3f",
        )
        has_delivery_date = st.checkbox(
            "Set a delivery date",
            value=order.delivery_date is not None,
            key=f"edit_has_delivery_date_{order.id}",
        )
        edit_delivery_date = (
            st.date_input(
                "Delivery date",
                value=order.delivery_date or date.today(),
                key=f"edit_delivery_date_{order.id}",
            )
            if has_delivery_date
            else None
        )
        has_delivery_time = st.checkbox(
            "Set a delivery time",
            value=order.delivery_time is not None,
            key=f"edit_has_delivery_time_{order.id}",
        )
        edit_delivery_time = (
            st.time_input(
                "Delivery time",
                value=order.delivery_time or time(9, 0),
                key=f"edit_delivery_time_{order.id}",
            )
            if has_delivery_time
            else None
        )
        edit_address = st.text_area(
            "Delivery address",
            value=order.delivery_address or "",
            key=f"edit_delivery_address_{order.id}",
        )
        edit_notes = st.text_area(
            "Order notes",
            value=order.notes or "",
            key=f"edit_order_notes_{order.id}",
        )
        edit_submitted = st.form_submit_button("Save order changes")

    if edit_submitted:
        try:
            data = OrderUpdate(
                customer_id=edit_customer_id,
                product_id=edit_product_id,
                quantity=Decimal(str(edit_quantity)),
                delivery_date=edit_delivery_date,
                delivery_time=edit_delivery_time,
                delivery_address=edit_address.strip() or None,
                notes=edit_notes.strip() or None,
            )
            with SessionLocal() as session:
                try:
                    update_order(
                        session,
                        order.id,
                        data,
                        actor=agent_principal("agent:orders-ui"),
                    )
                except AuthorizationError as exc:
                    if not exc.approval_required:
                        raise
                    current_order = get_order_by_id(
                        session, order.id, actor=actor
                    )
                    product = (
                        get_product_by_id(session, data.product_id)
                        if data.product_id is not None
                        else None
                    )
                    if current_order is None:
                        raise OrderServiceError("Order not found.")
                    requested_product = product or current_order.product
                    requested_quantity = data.quantity or current_order.quantity
                    expected_total = calculate_order_amounts(
                        requested_quantity,
                        requested_product.price
                        if requested_product.id != current_order.product_id
                        else current_order.unit_price,
                    ).total_amount
                    approval = create_approval_request(
                        session,
                        action_type=ActionCategory.HIGH_VALUE_ORDER_CREATION,
                        requested_by=agent_principal("agent:orders-ui"),
                        request_details={
                            "operation": "update",
                            "order_id": current_order.id,
                            "order": data.model_dump(
                                mode="json", exclude_unset=True
                            ),
                            "expected_product_price": requested_product.price,
                            "expected_total_amount": expected_total,
                            "expected_updated_at": current_order.updated_at,
                        },
                        reason="Order value change requires owner approval.",
                        entity_type="order",
                        entity_id=current_order.id,
                        order_id=current_order.id,
                    )
                    approval_notice = (
                        f"Order update request #{approval.id} is pending owner approval."
                    )
                else:
                    approval_notice = None
        except (
            ApprovalServiceError,
            AuthorizationError,
            OrderServiceError,
            ProductServiceError,
            SafetyConfigurationError,
            ValidationError,
            ValueError,
        ) as exc:
            st.error(f"Could not update order: {exc}")
        else:
            if approval_notice:
                st.session_state["order_notice"] = ("info", approval_notice)
            else:
                st.session_state["order_notice"] = ("success", "Order details updated.")
            st.rerun()

    next_statuses = sorted(STATUS_TRANSITIONS.get(order.order_status, set()) - {"cancelled"})
    if next_statuses:
        st.markdown("#### Update order status")
        with st.form(f"order_status_form_{order.id}"):
            new_status = st.selectbox(
                "Move order to",
                options=next_statuses,
                format_func=lambda value: STATUS_LABELS[value],
            )
            status_submitted = st.form_submit_button("Update status")
        if status_submitted:
            try:
                with SessionLocal() as session:
                    update_order_status(
                        session, order.id, new_status, actor=actor
                    )
            except OrderServiceError as exc:
                st.error(f"Could not update status: {exc}")
            else:
                st.session_state["order_notice"] = (
                    "success",
                    f"Order status changed to {STATUS_LABELS[new_status]}.",
                )
                st.rerun()

    if order.balance_amount > 0:
        st.markdown("#### Record a payment")
        with st.form(f"record_payment_form_{order.id}"):
            payment_amount = st.number_input(
                "Amount received",
                min_value=0.0,
                max_value=float(order.balance_amount),
                value=0.0,
                step=0.01,
                format="%.2f",
            )
            payment_method = st.selectbox(
                "Payment method",
                options=("cash", "bank_transfer", "card", "other"),
                key=f"payment_method_{order.id}",
            )
            st.caption(
                "Submitting a request does not record payment. The owner must "
                "verify evidence in the Approvals page."
            )
            payment_submitted = st.form_submit_button("Record payment")
        if payment_submitted:
            try:
                with SessionLocal() as session:
                    approval = create_approval_request(
                        session,
                        action_type=ActionCategory.PAYMENT_CONFIRMATION,
                        requested_by=agent_principal("agent:orders-ui"),
                        request_details={
                            "order_id": order.id,
                            "amount": Decimal(str(payment_amount)),
                            "payment_method": payment_method,
                        },
                        reason=(
                            "Payment was reported as received; owner must manually "
                            "verify evidence before recording."
                        ),
                        entity_type="order",
                        entity_id=order.id,
                        order_id=order.id,
                    )
            except (ApprovalServiceError, AuthorizationError, ValueError) as exc:
                st.error(f"Could not record payment: {exc}")
            else:
                st.session_state["order_notice"] = (
                    "info",
                    f"Payment request #{approval.id} is pending owner verification. "
                    "No payment record was created.",
                )
                st.rerun()

    st.markdown("#### Cancel order")
    with st.form(f"cancel_order_form_{order.id}"):
        cancellation_reason = st.text_area(
            "Reason for cancellation", max_chars=2000
        )
        confirm_cancellation = st.checkbox(
            "I confirm that this order should be cancelled"
        )
        cancel_submitted = st.form_submit_button("Cancel order")
    if cancel_submitted:
        if not confirm_cancellation:
            st.error("Confirm the cancellation before continuing.")
        else:
            try:
                with SessionLocal() as session:
                    approval = create_approval_request(
                        session,
                        action_type=ActionCategory.ORDER_CANCELLATION,
                        requested_by=agent_principal("agent:orders-ui"),
                        request_details={
                            "order_id": order.id,
                            "customer_id": order.customer_id,
                            "reason": cancellation_reason,
                        },
                        reason="Order cancellation requires owner approval.",
                        entity_type="order",
                        entity_id=order.id,
                        order_id=order.id,
                    )
            except (ApprovalServiceError, AuthorizationError, ValueError) as exc:
                st.error(f"Could not cancel order: {exc}")
            else:
                st.session_state["order_notice"] = (
                    "info",
                    f"Cancellation request #{approval.id} is pending owner approval. "
                    "The order remains unchanged.",
                )
                st.rerun()


def render_order_page() -> None:
    """Render order creation, search, details, and safe order actions."""
    render_page_header(
        "Operations",
        "Order Management",
        "Create and track customer orders, delivery progress, and payments.",
    )
    actor = st.session_state.get("orderpilot_demo_owner")
    if not is_authenticated_owner(actor):
        if owner_pin_is_configured():
            st.info("Authenticate on Owner Approvals to access order records.")
        else:
            st.warning(owner_pin_setup_message())
        return
    _show_notice()

    form_options = _load_order_form_options(actor)
    if form_options is None:
        return
    customers, active_products, all_products = form_options
    _create_order_section(customers, active_products)

    st.divider()
    st.subheader("Orders")
    search_text = st.text_input(
        "Search by order number or customer",
        placeholder="Enter an order number or customer name",
        key="order_search",
    )
    filter_columns = st.columns(2)
    selected_status_label = filter_columns[0].selectbox(
        "Filter by status",
        options=("All statuses", *[STATUS_LABELS[status] for status in ORDER_STATUSES]),
        key="order_status_filter",
    )
    selected_status = next(
        (
            status
            for status, label in STATUS_LABELS.items()
            if label == selected_status_label
        ),
        None,
    )
    filter_by_date = filter_columns[1].checkbox(
        "Filter by delivery date", key="order_filter_by_date"
    )
    delivery_date_filter = (
        filter_columns[1].date_input(
            "Delivery date", value=date.today(), key="order_delivery_filter_date"
        )
        if filter_by_date
        else None
    )
    try:
        with SessionLocal() as session:
            orders = search_orders(session, search_text, actor=actor)
            if selected_status or delivery_date_filter:
                matching_filters = filter_orders(
                    session,
                    status=selected_status,
                    delivery_date=delivery_date_filter,
                    actor=actor,
                )
                matching_ids = {order.id for order in matching_filters}
                orders = [order for order in orders if order.id in matching_ids]
    except OrderServiceError as exc:
        st.error(f"Could not load orders: {exc}")
        return

    if not orders:
        st.info("No matching orders yet. Create an order above to get started.")
        return

    st.dataframe(
        [
            {
                "Order": order.order_number,
                "Customer": order.customer.name,
                "Product": order.product.name,
                "Quantity": f"{order.quantity.normalize()} {order.unit}",
                "Delivery date": order.delivery_date or "Not scheduled",
                "Status": STATUS_LABELS.get(order.order_status, order.order_status),
                "Payment": order.payment_status.replace("_", " ").title(),
                "Total": f"{order.total_amount:,.2f}",
                "Balance": f"{order.balance_amount:,.2f}",
            }
            for order in orders
        ],
        hide_index=True,
        use_container_width=True,
    )

    order_by_id = {order.id: order for order in orders}
    selected_order_id = st.selectbox(
        "Select an order to view or manage",
        options=list(order_by_id),
        format_func=lambda value: (
            f"{order_by_id[value].order_number} — "
            f"{order_by_id[value].customer.name}"
        ),
        key="selected_order_detail",
    )
    _render_order_details(
        order_by_id[selected_order_id], customers, all_products, actor
    )
