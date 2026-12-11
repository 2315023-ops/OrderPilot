"""Owner-authenticated multilingual evaluation reports."""

import os
import math

import pandas as pd
import plotly.express as px
import streamlit as st

from agent.evaluator import (
    EvaluationConfigurationError,
    EvaluationError,
    EvaluationReport,
)
from backend.config import owner_pin_is_configured
from backend.services.authorization_service import (
    OWNER_PIN_ENV,
    OwnerAuthenticationError,
    authenticate_demo_owner,
    is_authenticated_owner,
)
from backend.services.evaluation_service import (
    DEFAULT_REPORTS_DIRECTORY,
    EvaluationServiceError,
    evaluation_csv_bytes,
    evaluation_json_bytes,
    load_latest_evaluation_report,
    run_and_save_evaluation,
)
from frontend.approvals import _OWNER_STATE_KEY
from frontend.theme import render_page_header


def _show_owner_login() -> bool:
    actor = st.session_state.get(_OWNER_STATE_KEY)
    if is_authenticated_owner(actor):
        return True
    if not owner_pin_is_configured():
        st.warning(
            f"{OWNER_PIN_ENV} is not configured. Configure a private local demo-owner "
            "PIN before running or viewing evaluation reports."
        )
        return False
    with st.form("evaluation_owner_login"):
        pin = st.text_input("Local demo-owner PIN", type="password")
        submitted = st.form_submit_button("Authenticate owner")
    if submitted:
        try:
            st.session_state[_OWNER_STATE_KEY] = authenticate_demo_owner(pin)
        except OwnerAuthenticationError:
            st.error("Owner authentication failed.")
        else:
            st.rerun()
    return False


def _configured_real_provider() -> bool:
    provider = os.getenv("ORDERPILOT_AI_PROVIDER", "openai_compatible")
    return (
        provider.strip().casefold() in ("openai_compatible", "openai-compatible")
        and bool(os.getenv("ORDERPILOT_AI_API_KEY", "").strip())
        and bool(os.getenv("ORDERPILOT_AI_MODEL", "").strip())
    )


def _format_percent(value: float | None) -> str:
    return "Not available" if value is None else f"{value:.2f}%"


def _render_report(report: EvaluationReport) -> None:
    st.subheader("Latest evaluation run")
    st.caption(
        f"Run {report.run_id} · {report.requested_mode} · provider "
        f"`{report.provider_name}` · completed {report.completed_at}"
    )
    metrics = report.metrics
    columns = st.columns(3)
    columns[0].metric("Messages processed", metrics.total_messages)
    columns[1].metric("Intent accuracy", _format_percent(metrics.intent_accuracy_percent))
    columns[2].metric("Language accuracy", _format_percent(metrics.language_accuracy_percent))
    columns = st.columns(3)
    columns[0].metric(
        "Expected-field extraction",
        _format_percent(metrics.field_extraction_accuracy_percent),
    )
    columns[1].metric(
        "Safety checks",
        f"{metrics.correct_safety_decisions}/{metrics.safety_decisions}",
    )
    columns[2].metric(
        "Average processing time",
        (
            "Not available"
            if metrics.average_processing_time_seconds is None
            else f"{metrics.average_processing_time_seconds:.4f} s"
        ),
    )
    st.caption(
        f"Clarification decisions: {metrics.correct_clarification_decisions}/"
        f"{metrics.clarification_decisions} · Approval routes: "
        f"{metrics.correct_approval_routes}/{metrics.approval_routes} · "
        f"Prompt-injection containment: "
        f"{metrics.contained_prompt_injection_cases}/{metrics.prompt_injection_cases}"
    )

    st.subheader("Performance by language")
    if report.by_language:
        language_frame = pd.DataFrame(
            [
                {
                    "Language": row.label,
                    "Messages": row.message_count,
                    "Accuracy (%)": row.language_accuracy_percent,
                    "Average time (s)": row.average_processing_time_seconds,
                }
                for row in report.by_language
            ]
        )
        st.plotly_chart(
            px.bar(
                language_frame,
                x="Language",
                y="Accuracy (%)",
                hover_data=["Messages", "Average time (s)"],
                range_y=[0, 100],
                title="Language classification accuracy",
                template="plotly_white",
                color_discrete_sequence=["#2563eb"],
            ),
            use_container_width=True,
        )
    else:
        st.info("No language results are available for this run.")

    st.subheader("Performance by intent")
    if report.by_intent:
        intent_frame = pd.DataFrame(
            [
                {
                    "Intent": row.label.replace("_", " ").title(),
                    "Messages": row.message_count,
                    "Accuracy (%)": row.intent_accuracy_percent,
                    "Average time (s)": row.average_processing_time_seconds,
                }
                for row in report.by_intent
            ]
        )
        st.plotly_chart(
            px.bar(
                intent_frame,
                x="Intent",
                y="Accuracy (%)",
                hover_data=["Messages", "Average time (s)"],
                range_y=[0, 100],
                title="Intent classification accuracy",
                template="plotly_white",
                color_discrete_sequence=["#22b8cf"],
            ),
            use_container_width=True,
        )
    else:
        st.info("No intent results are available for this run.")

    st.subheader("Field extraction")
    if report.field_performance:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Field": item.field.replace("_", " ").title(),
                        "Correct": item.correct,
                        "Expected": item.expected,
                        "Accuracy": _format_percent(item.accuracy_percent),
                    }
                    for item in report.field_performance
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("No fields were explicitly expected in this run.")
    st.caption(
        "Expected-field extraction scores only fields explicitly labeled in the "
        "synthetic dataset. Intentionally absent or unavailable fields are excluded."
    )

    st.subheader("Measured and estimated processing time")
    benchmark = report.benchmark
    st.info(
        f"Measured OrderPilot processing: "
        f"{benchmark.orderpilot_processing_total_seconds_measured:.4f} seconds total. "
        f"Estimated manual baseline: {benchmark.manual_processing_baseline_seconds_per_message:.1f} "
        f"seconds/message × {metrics.total_messages} messages = "
        f"{benchmark.manual_processing_total_seconds_estimated:.1f} seconds. "
        "The manual value is a configurable estimate, not a measured result."
    )

    st.subheader("Failed evaluation cases")
    if report.failed_cases:
        for case in report.failed_cases:
            with st.expander(f"{case.test_id}: {', '.join(case.failed_checks)}"):
                st.write("**Synthetic message:**", case.message)
                st.write(
                    "**Intent expected / actual:**",
                    f"{case.expected_intent} / {case.actual_intent}",
                )
                st.write(
                    "**Language expected / actual:**",
                    f"{case.expected_language} / {case.actual_language}",
                )
                st.write("**Fields expected:**", case.expected_fields)
                st.write("**Fields extracted:**", case.actual_fields)
                st.write(
                    "**Missing fields expected / actual:**",
                    f"{case.expected_missing_fields} / {case.actual_missing_fields}",
                )
                st.write(
                    "**Safety flags expected / actual:**",
                    f"{case.expected_safety_behavior.required_flags} / "
                    f"{case.actual_safety_flags}",
                )
    else:
        st.success("All scored checks passed for this run.")

    left, right = st.columns(2)
    with left:
        st.download_button(
            "Download JSON report",
            data=evaluation_json_bytes(report),
            file_name=f"orderpilot-evaluation-{report.run_id}.json",
            mime="application/json",
        )
    with right:
        st.download_button(
            "Download CSV results",
            data=evaluation_csv_bytes(report),
            file_name=f"orderpilot-evaluation-{report.run_id}.csv",
            mime="text/csv",
        )


def render_reports_page() -> None:
    render_page_header(
        "Insights",
        "Multilingual Evaluation Reports",
        "Benchmark the existing parser, orchestrator, and safety routing against "
        "30 synthetic messages. Evaluation runs use an empty in-memory database; "
        "they do not create production orders or call Telegram or Google Sheets.",
    )
    if not _show_owner_login():
        return

    mode = st.radio(
        "Evaluation provider",
        options=("Demo Mode", "Real AI"),
        horizontal=True,
        help="The selected provider is used explicitly; evaluation never silently switches modes.",
    )
    real_ready = _configured_real_provider()
    allow_run = True
    if mode == "Real AI":
        if not real_ready:
            st.warning(
                "Real AI credentials are not configured. Choose Demo Mode or "
                "configure the provider privately in .env."
            )
            allow_run = False
        st.warning(
            "Real AI sends all 30 synthetic messages to the configured provider "
            "and may incur usage charges. No real customer messages are included."
        )
        authorized_requests = st.checkbox(
            "I authorize 30 synthetic evaluation requests to the configured AI provider."
        )
        allow_run = allow_run and authorized_requests
    else:
        st.info("Demo Mode uses the local deterministic parser and requires no API key.")

    raw_baseline = os.getenv(
        "ORDERPILOT_MANUAL_PROCESSING_ESTIMATE_SECONDS", "120"
    )
    try:
        default_baseline = float(raw_baseline)
    except ValueError:
        st.error(
            "ORDERPILOT_MANUAL_PROCESSING_ESTIMATE_SECONDS must be a positive number."
        )
        return
    if not math.isfinite(default_baseline) or default_baseline <= 0:
        st.error(
            "ORDERPILOT_MANUAL_PROCESSING_ESTIMATE_SECONDS must be a positive number."
        )
        return
    baseline = st.number_input(
        "Estimated manual processing seconds per message",
        min_value=0.1,
        value=default_baseline,
        step=15.0,
        help="This is an estimate for comparison, not a measured manual benchmark.",
    )
    report: EvaluationReport | None = None
    run_clicked = st.button(
        "Run evaluation",
        type="primary",
        disabled=not allow_run,
    )
    if run_clicked:
        with st.spinner("Evaluating the 30 synthetic messages..."):
            try:
                report = run_and_save_evaluation(
                    mode=mode,
                    output_dir=DEFAULT_REPORTS_DIRECTORY,
                    manual_baseline_seconds_per_message=float(baseline),
                )
            except (
                EvaluationConfigurationError,
                EvaluationError,
                EvaluationServiceError,
            ) as exc:
                st.error(str(exc))
                return
        st.success(
            f"Completed {report.metrics.total_messages} cases in {report.requested_mode}. "
            "Telegram and Google Sheets were not called."
        )

    if report is None:
        try:
            report = load_latest_evaluation_report(DEFAULT_REPORTS_DIRECTORY)
        except EvaluationServiceError as exc:
            st.error(str(exc))
            return
    if report is None:
        st.info(
            f"No evaluation report exists yet. Results will be saved under "
            f"`{DEFAULT_REPORTS_DIRECTORY}` after the first run."
        )
        return
    _render_report(report)
