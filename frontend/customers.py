"""Streamlit customer management page."""

import streamlit as st
from pydantic import ValidationError

from backend.config import owner_pin_is_configured, owner_pin_setup_message
from backend.database import SessionLocal
from backend.schemas import CustomerCreate
from backend.services.authorization_service import is_authenticated_owner
from backend.services.customer_service import (
    CustomerServiceError,
    create_customer,
    delete_customer,
    search_customers,
    update_customer,
)
from frontend.theme import render_page_header

LANGUAGE_LABELS = {
    "ta": "Tamil",
    "tanglish": "Tanglish",
    "en": "English",
}
LANGUAGE_OPTIONS = ("ta", "tanglish", "en")


def _show_notice() -> None:
    notice = st.session_state.pop("customer_notice", None)
    if notice is not None:
        level, message = notice
        if level == "success":
            st.success(message)
        else:
            st.error(message)


def _language_label(language: str) -> str:
    return LANGUAGE_LABELS.get(language, f"Other ({language})")


def _form_language_options(current_language: str | None = None) -> tuple[str, ...]:
    if current_language and current_language not in LANGUAGE_OPTIONS:
        return (*LANGUAGE_OPTIONS, current_language)
    return LANGUAGE_OPTIONS


def render_customer_page() -> None:
    """Render customer creation, search, editing, and safe deletion controls."""
    render_page_header(
        "Operations",
        "Customer Management",
        "Keep customer contact details and language preferences up to date.",
    )
    actor = st.session_state.get("orderpilot_demo_owner")
    if not is_authenticated_owner(actor):
        if owner_pin_is_configured():
            st.info("Authenticate on Owner Approvals to access customer records.")
        else:
            st.warning(owner_pin_setup_message())
        return
    _show_notice()

    with st.expander("Add customer", expanded=True):
        with st.form("add_customer_form", clear_on_submit=True):
            name = st.text_input("Name", max_chars=150)
            phone = st.text_input("Phone number", max_chars=32)
            language = st.selectbox(
                "Preferred language",
                options=LANGUAGE_OPTIONS,
                format_func=_language_label,
            )
            address = st.text_area("Address")
            notes = st.text_area("Notes")
            add_submitted = st.form_submit_button("Add customer", type="primary")

        if add_submitted:
            try:
                data = CustomerCreate(
                    name=name,
                    phone=phone or None,
                    address=address or None,
                    preferred_language=language,
                    notes=notes or None,
                )
                with SessionLocal() as session:
                    create_customer(session, data, actor=actor)
            except (CustomerServiceError, ValidationError) as exc:
                st.error(f"Could not add customer: {exc}")
            else:
                st.session_state["customer_notice"] = (
                    "success",
                    "Customer added successfully.",
                )
                st.rerun()

    st.subheader("Customers")
    search_text = st.text_input(
        "Search by name or phone number",
        key="customer_search",
        placeholder="Enter a name or phone number",
    )
    try:
        with SessionLocal() as session:
            customers = search_customers(session, search_text, actor=actor)
    except CustomerServiceError as exc:
        st.error(f"Could not load customers: {exc}")
        return

    if not customers:
        st.info("No customers found. Add a customer above to get started.")
        return

    st.dataframe(
        [
            {
                "Name": customer.name,
                "Phone": customer.phone or "Not provided",
                "Language": _language_label(customer.preferred_language),
            }
            for customer in customers
        ],
        hide_index=True,
        use_container_width=True,
    )

    customer_by_id = {customer.id: customer for customer in customers}
    selected_id = st.selectbox(
        "Customer details",
        options=list(customer_by_id),
        format_func=lambda customer_id: (
            f"{customer_by_id[customer_id].name} "
            f"({customer_by_id[customer_id].phone or 'no phone'})"
        ),
    )
    customer = customer_by_id[selected_id]

    with st.expander(f"Details for {customer.name}"):
        st.write(f"**Phone:** {customer.phone or 'Not provided'}")
        st.write(f"**Preferred language:** {_language_label(customer.preferred_language)}")
        st.write(f"**Address:** {customer.address or 'Not provided'}")
        st.write(f"**Notes:** {customer.notes or 'None'}")

    st.subheader("Edit customer")
    with st.form(f"edit_customer_form_{customer.id}"):
        edit_name = st.text_input("Name", value=customer.name, max_chars=150)
        edit_phone = st.text_input(
            "Phone number", value=customer.phone or "", max_chars=32
        )
        language_options = _form_language_options(customer.preferred_language)
        selected_language = st.selectbox(
            "Preferred language",
            options=language_options,
            index=language_options.index(customer.preferred_language),
            format_func=_language_label,
        )
        edit_address = st.text_area("Address", value=customer.address or "")
        edit_notes = st.text_area("Notes", value=customer.notes or "")
        edit_submitted = st.form_submit_button("Save customer changes")

    if edit_submitted:
        try:
            data = CustomerCreate(
                name=edit_name,
                phone=edit_phone or None,
                address=edit_address or None,
                preferred_language=selected_language,
                notes=edit_notes or None,
            )
            with SessionLocal() as session:
                update_customer(session, customer.id, data, actor=actor)
        except (CustomerServiceError, ValidationError) as exc:
            st.error(f"Could not update customer: {exc}")
        else:
            st.session_state["customer_notice"] = (
                "success",
                "Customer details updated.",
            )
            st.rerun()

    st.subheader("Delete customer")
    with st.form(f"delete_customer_form_{customer.id}"):
        confirmed = st.checkbox(
            f"I confirm that {customer.name} should be deleted."
        )
        delete_submitted = st.form_submit_button("Delete customer")

    if delete_submitted:
        if not confirmed:
            st.warning("Confirm deletion using the checkbox before continuing.")
        else:
            try:
                with SessionLocal() as session:
                    delete_customer(session, customer.id, actor=actor)
            except CustomerServiceError as exc:
                st.error(f"Could not delete customer: {exc}")
            else:
                st.session_state["customer_notice"] = (
                    "success",
                    "Customer deleted.",
                )
                st.rerun()
