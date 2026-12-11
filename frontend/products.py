"""Streamlit product management page."""

from decimal import Decimal

import streamlit as st
from pydantic import ValidationError

from backend.database import SessionLocal
from backend.models import Product
from backend.schemas import ProductCreate
from backend.services.approval_service import (
    ApprovalServiceError,
    create_approval_request,
)
from backend.services.authorization_service import (
    ActionCategory,
    AuthorizationError,
    agent_principal,
)
from backend.services.product_service import (
    ProductServiceError,
    activate_product,
    deactivate_product,
    search_products,
    update_product,
)
from frontend.theme import render_page_header

UNIT_OPTIONS = (
    "piece",
    "kg",
    "g",
    "box",
    "bag",
    "dozen",
    "litre",
    "ml",
    "pack",
    "unit",
)


def _display_product_name(product: Product) -> str:
    if (product.description or "").startswith("DEMO DATA:"):
        return f"{product.name} (DEMO)"
    return product.name


def _show_notice() -> None:
    notice = st.session_state.pop("product_notice", None)
    if notice is not None:
        level, message = notice
        if level == "success":
            st.success(message)
        elif level == "info":
            st.info(message)
        else:
            st.error(message)


def _unit_options(current_unit: str | None = None) -> tuple[str, ...]:
    if current_unit and current_unit not in UNIT_OPTIONS:
        return (*UNIT_OPTIONS, current_unit)
    return UNIT_OPTIONS


def render_product_page() -> None:
    """Render product creation, search, editing, and activation controls."""
    render_page_header(
        "Catalog",
        "Product Management",
        "Maintain the products and prices available to your business.",
    )
    _show_notice()

    with st.expander("Add product", expanded=True):
        with st.form("add_product_form", clear_on_submit=True):
            name = st.text_input("Product name", max_chars=150)
            description = st.text_area("Description")
            price = st.number_input(
                "Price",
                min_value=0.0,
                step=0.01,
                format="%.2f",
            )
            unit = st.selectbox("Unit", options=UNIT_OPTIONS)
            add_submitted = st.form_submit_button("Add product", type="primary")

        if add_submitted:
            try:
                data = ProductCreate(
                    name=name,
                    description=description or None,
                    price=Decimal(str(price)),
                    unit=unit,
                    is_active=True,
                )
                with SessionLocal() as session:
                    approval = create_approval_request(
                        session,
                        action_type=ActionCategory.PRICE_MODIFICATION,
                        requested_by=agent_principal("agent:products-ui"),
                        request_details={
                            "operation": "create_product",
                            "product": data.model_dump(mode="json"),
                        },
                        reason=(
                            "Adding a catalog product establishes a business price "
                            "and requires owner approval."
                        ),
                        entity_type="product",
                    )
            except (
                ApprovalServiceError,
                AuthorizationError,
                ProductServiceError,
                ValidationError,
            ) as exc:
                st.error(f"Could not add product: {exc}")
            else:
                st.session_state["product_notice"] = (
                    "info",
                    f"Product request #{approval.id} is pending owner approval.",
                )
                st.rerun()

    st.subheader("Products")
    search_text = st.text_input(
        "Search by product name",
        key="product_search",
        placeholder="Enter a product name",
    )
    try:
        with SessionLocal() as session:
            products = search_products(session, search_text)
    except ProductServiceError as exc:
        st.error(f"Could not load products: {exc}")
        return

    if not products:
        st.info("No products found. Add a product above to get started.")
        return

    st.dataframe(
        [
            {
                "Name": _display_product_name(product),
                "Price": f"{product.price:.2f}",
                "Unit": product.unit,
                "Status": "Active" if product.is_active else "Inactive",
            }
            for product in products
        ],
        hide_index=True,
        use_container_width=True,
    )

    product_by_id = {product.id: product for product in products}
    selected_id = st.selectbox(
        "Product details",
        options=list(product_by_id),
        format_func=lambda product_id: (
            f"{_display_product_name(product_by_id[product_id])} "
            f"({'active' if product_by_id[product_id].is_active else 'inactive'})"
        ),
    )
    product = product_by_id[selected_id]

    with st.expander(f"Details for {product.name}"):
        st.write(f"**Description:** {product.description or 'Not provided'}")
        st.write(f"**Price:** {product.price:.2f} per {product.unit}")
        st.write(f"**Status:** {'Active' if product.is_active else 'Inactive'}")

    st.subheader("Edit product")
    with st.form(f"edit_product_form_{product.id}"):
        edit_name = st.text_input("Product name", value=product.name, max_chars=150)
        edit_description = st.text_area(
            "Description", value=product.description or ""
        )
        edit_price = st.number_input(
            "Price",
            min_value=0.0,
            value=float(product.price),
            step=0.01,
            format="%.2f",
        )
        unit_options = _unit_options(product.unit)
        edit_unit = st.selectbox(
            "Unit",
            options=unit_options,
            index=unit_options.index(product.unit),
        )
        edit_submitted = st.form_submit_button("Save product changes")

    if edit_submitted:
        try:
            data = ProductCreate(
                name=edit_name,
                description=edit_description or None,
                price=Decimal(str(edit_price)),
                unit=edit_unit,
                is_active=product.is_active,
            )
            with SessionLocal() as session:
                if data.price != product.price:
                    approval = create_approval_request(
                        session,
                        action_type=ActionCategory.PRICE_MODIFICATION,
                        requested_by=agent_principal("agent:products-ui"),
                        request_details={
                            "operation": "update_product",
                            "product_id": product.id,
                            "original_price": product.price,
                            "product": data.model_dump(mode="json"),
                        },
                        reason="Product price change requires owner approval.",
                        entity_type="product",
                        entity_id=product.id,
                    )
                    notice = (
                        "info",
                        f"Price change request #{approval.id} is pending owner approval.",
                    )
                else:
                    update_product(
                        session,
                        product.id,
                        data,
                        actor=agent_principal("agent:products-ui"),
                    )
                    notice = ("success", "Product details updated.")
        except (
            ApprovalServiceError,
            AuthorizationError,
            ProductServiceError,
            ValidationError,
        ) as exc:
            st.error(f"Could not update product: {exc}")
        else:
            st.session_state["product_notice"] = notice
            st.rerun()

    action_label = "Deactivate product" if product.is_active else "Activate product"
    st.subheader("Product availability")
    with st.form(f"product_status_form_{product.id}"):
        status_submitted = st.form_submit_button(action_label)

    if status_submitted:
        try:
            with SessionLocal() as session:
                if product.is_active:
                    deactivate_product(session, product.id)
                else:
                    activate_product(session, product.id)
        except ProductServiceError as exc:
            st.error(f"Could not change product status: {exc}")
        else:
            status = "deactivated" if product.is_active else "activated"
            st.session_state["product_notice"] = (
                "success",
                f"Product {status}.",
            )
            st.rerun()
