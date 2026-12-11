"""OrderPilot Streamlit home page."""

import os

import streamlit as st
from backend.config import load_project_environment

load_project_environment()

from backend.database import (
    DatabaseInitializationError,
    initialize_database,
)
from frontend.agent_console import render_agent_console
from frontend.automation import render_automation_page
from frontend.approvals import render_approvals_page
from frontend.customers import render_customer_page
from frontend.dashboard import render_dashboard
from frontend.google_sheets import render_google_sheets_page
from frontend.orders import render_order_page
from frontend.products import render_product_page
from frontend.reports import render_reports_page
from frontend.telegram import render_telegram_page
from frontend.theme import apply_orderpilot_theme

DEMO_MODE = os.getenv("ORDERPILOT_DEMO_MODE", "false").strip().lower() == "true"

st.set_page_config(page_title="OrderPilot", layout="wide")
apply_orderpilot_theme()

try:
    initialize_database()
except DatabaseInitializationError as exc:
    st.error(f"Database initialization failed: {exc}")
    st.stop()

st.sidebar.markdown(
    """
    <div class="orderpilot-brand">
        <div class="orderpilot-mark">OP</div>
        <div>
            <div class="orderpilot-name">OrderPilot</div>
            <div class="orderpilot-tagline">Multilingual order operations</div>
        </div>
    </div>
    """,
    unsafe_allow_html=True,
)
st.sidebar.caption("SMALL BUSINESS WORKSPACE")
if DEMO_MODE:
    st.sidebar.success("DEMO MODE · Local parser")
else:
    st.sidebar.info("Parser mode is selected in Agent Console")
st.sidebar.divider()
selected_page = st.sidebar.radio(
    "Navigation",
    options=(
        "Dashboard",
        "Agent Console",
        "Customers",
        "Products",
        "Orders",
        "Owner Approvals",
        "Telegram Integration",
        "Background Automation",
        "Google Sheets Integration",
        "Evaluation Reports",
    ),
    label_visibility="collapsed",
)

st.markdown(
    '<div class="workspace-eyebrow">OrderPilot / Business workspace</div>',
    unsafe_allow_html=True,
)
if selected_page == "Dashboard":
    render_dashboard()
elif selected_page == "Agent Console":
    render_agent_console()
elif selected_page == "Customers":
    render_customer_page()
elif selected_page == "Products":
    render_product_page()
elif selected_page == "Orders":
    render_order_page()
elif selected_page == "Owner Approvals":
    render_approvals_page()
elif selected_page == "Telegram Integration":
    render_telegram_page()
elif selected_page == "Background Automation":
    render_automation_page()
elif selected_page == "Google Sheets Integration":
    render_google_sheets_page()
elif selected_page == "Evaluation Reports":
    render_reports_page()
else:
    render_telegram_page()
