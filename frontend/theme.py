"""Shared visual theme for the OrderPilot Streamlit workspace."""

from html import escape

import streamlit as st


def render_page_header(section: str, title: str, description: str) -> None:
    """Render a consistent, accessible heading at the top of each workspace page."""
    st.markdown(
        f'<div class="page-section-label">{escape(section)}</div>',
        unsafe_allow_html=True,
    )
    st.title(title)
    st.caption(description)


def apply_orderpilot_theme() -> None:
    """Apply the shared responsive visual system without changing page behavior."""
    st.markdown(
        """
        <style>
        :root {
            --op-ink: #172b3a;
            --op-muted: #637586;
            --op-navy: #102a36;
            --op-blue: #147d78;
            --op-cyan: #35b8a6;
            --op-lime: #b7e4c7;
            --op-surface: #ffffff;
            --op-page: #f3f7f6;
            --op-border: #dce8e5;
            --op-shadow: 0 12px 32px rgba(16, 42, 54, 0.06);
        }
        [data-testid="stAppViewContainer"] {
            background:
                radial-gradient(ellipse at 86% 0%, rgba(53, 184, 166, 0.09), transparent 30rem),
                var(--op-page);
            color: var(--op-ink);
        }
        [data-testid="stHeader"] {
            background: transparent;
        }
        .block-container {
            max-width: 1480px;
            padding-top: 2.4rem;
            padding-bottom: 4rem;
        }
        [data-testid="stSidebar"] {
            background: linear-gradient(165deg, #102a36 0%, #163d49 55%, #102a36 100%);
            border-right: 1px solid rgba(255, 255, 255, 0.08);
        }
        [data-testid="stSidebar"] [data-testid="stMarkdownContainer"],
        [data-testid="stSidebar"] label,
        [data-testid="stSidebar"] p {
            color: #dce6f4;
        }
        [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] h1,
        [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] h2,
        [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] h3 {
            color: #ffffff;
        }
        [data-testid="stSidebar"] [role="radiogroup"] label {
            border-radius: 9px;
            min-height: 2.55rem;
            padding: 0.45rem 0.65rem;
            transition: background-color 120ms ease, color 120ms ease;
        }
        [data-testid="stSidebar"] [role="radiogroup"] label:hover {
            background: rgba(255, 255, 255, 0.08);
        }
        [data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) {
            background: rgba(53, 184, 166, 0.2);
            box-shadow: inset 3px 0 0 var(--op-cyan);
        }
        .orderpilot-brand {
            display: flex;
            align-items: center;
            gap: 0.75rem;
            margin: 0.4rem 0 0.75rem;
        }
        .orderpilot-mark {
            display: grid;
            width: 2.5rem;
            height: 2.5rem;
            place-items: center;
            border-radius: 0.8rem;
            background: linear-gradient(135deg, var(--op-blue), var(--op-cyan));
            box-shadow: 0 7px 18px rgba(53, 184, 166, 0.24);
            color: #ffffff;
            font-size: 0.9rem;
            font-weight: 800;
            letter-spacing: 0.04em;
        }
        .orderpilot-name {
            color: #ffffff;
            font-size: 1.1rem;
            font-weight: 750;
            line-height: 1.25;
        }
        .orderpilot-tagline {
            color: #aebdd2;
            font-size: 0.73rem;
            line-height: 1.35;
        }
        .workspace-eyebrow {
            display: inline-flex;
            margin: 0 0 0.9rem;
            padding: 0.32rem 0.65rem;
            border: 1px solid rgba(20, 125, 120, 0.14);
            border-radius: 999px;
            background: rgba(255, 255, 255, 0.72);
            color: var(--op-blue);
            font-size: 0.68rem;
            font-weight: 750;
            letter-spacing: 0.09em;
            text-transform: uppercase;
        }
        .page-section-label {
            margin: 0 0 0.35rem;
            color: var(--op-blue);
            font-size: 0.7rem;
            font-weight: 800;
            letter-spacing: 0.13em;
            text-transform: uppercase;
        }
        h1, h2, h3 {
            color: var(--op-ink);
            letter-spacing: -0.025em;
        }
        h1 {
            margin: 0 0 0.15rem;
            font-size: clamp(2rem, 3vw, 2.65rem);
            font-weight: 780;
            letter-spacing: -0.045em;
        }
        h2 {
            margin-top: 1.65rem;
            font-size: 1.34rem;
            font-weight: 720;
        }
        h3 {
            font-size: 1.08rem;
            font-weight: 700;
        }
        [data-testid="stCaptionContainer"] {
            color: var(--op-muted);
            font-size: 0.92rem;
            line-height: 1.55;
        }
        .page-section-label + div + [data-testid="stCaptionContainer"] {
            max-width: 860px;
            margin-top: 0.25rem;
            margin-bottom: 1.45rem;
        }
        [data-testid="stMetric"] {
            min-height: 7.3rem;
            padding: 1.05rem 1.15rem;
            border: 1px solid var(--op-border);
            border-radius: 1rem;
            background: linear-gradient(145deg, #ffffff 0%, #fafffe 100%);
            box-shadow: 0 5px 18px rgba(16, 42, 54, 0.045);
            transition: transform 140ms ease, box-shadow 140ms ease;
        }
        [data-testid="stMetric"]:hover {
            transform: translateY(-2px);
            box-shadow: var(--op-shadow);
        }
        [data-testid="stMetricLabel"] p {
            color: var(--op-muted);
            font-size: 0.8rem;
            font-weight: 650;
        }
        [data-testid="stMetricValue"] {
            color: var(--op-ink);
            font-size: 1.8rem;
            font-weight: 760;
        }
        [data-testid="stDataFrame"],
        [data-testid="stTable"] {
            overflow: hidden;
            border: 1px solid var(--op-border);
            border-radius: 1rem;
            background: var(--op-surface);
            box-shadow: 0 4px 16px rgba(16, 42, 54, 0.035);
        }
        [data-testid="stForm"],
        [data-testid="stExpander"] {
            border-color: var(--op-border);
            border-radius: 1rem;
            background: rgba(255, 255, 255, 0.82);
        }
        [data-testid="stExpander"] summary {
            color: var(--op-ink);
            font-weight: 650;
        }
        [data-testid="stTextInput"] input,
        [data-testid="stTextArea"] textarea,
        [data-testid="stNumberInput"] input,
        [data-testid="stSelectbox"] [data-baseweb="select"] > div,
        [data-testid="stDateInput"] input,
        [data-testid="stTimeInput"] input {
            border-color: #d5e2df;
            border-radius: 0.72rem;
            background: #ffffff;
        }
        [data-testid="stTextInput"] input:focus,
        [data-testid="stTextArea"] textarea:focus,
        [data-testid="stNumberInput"] input:focus {
            border-color: var(--op-blue);
            box-shadow: 0 0 0 3px rgba(20, 125, 120, 0.12);
        }
        .stButton > button,
        [data-testid="stFormSubmitButton"] > button,
        [data-testid="stDownloadButton"] > button {
            min-height: 2.7rem;
            border-radius: 0.72rem;
            font-weight: 680;
            transition: transform 130ms ease, box-shadow 130ms ease, border-color 130ms ease;
        }
        .stButton > button:hover,
        [data-testid="stFormSubmitButton"] > button:hover,
        [data-testid="stDownloadButton"] > button:hover {
            transform: translateY(-1px);
            box-shadow: 0 7px 18px rgba(20, 125, 120, 0.16);
        }
        [data-testid="stFormSubmitButton"] button[kind="primary"],
        .stButton > button[kind="primary"] {
            border-color: transparent;
            background: linear-gradient(120deg, #147d78, #249c91);
            color: #ffffff;
        }
        [data-testid="stAlert"] {
            border-radius: 0.9rem;
            border-width: 1px;
        }
        [data-testid="stTabs"] [role="tablist"] {
            gap: 0.45rem;
            border-bottom-color: var(--op-border);
        }
        [data-testid="stTabs"] button[role="tab"] {
            border-radius: 0.7rem 0.7rem 0 0;
            font-weight: 650;
        }
        [data-testid="stPlotlyChart"] {
            padding: 0.45rem;
            border: 1px solid var(--op-border);
            border-radius: 1rem;
            background: var(--op-surface);
            box-shadow: 0 4px 16px rgba(16, 42, 54, 0.035);
        }
        @media (max-width: 768px) {
            .block-container {
                padding: 1.3rem 1rem 2.4rem;
            }
            [data-testid="stMetric"] {
                min-height: auto;
                padding: 0.8rem;
            }
            h1 {
                font-size: 1.9rem;
            }
            [data-testid="stMetricValue"] {
                font-size: 1.45rem;
            }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
