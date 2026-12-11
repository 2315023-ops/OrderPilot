from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from backend.services.evaluation_service import run_and_save_evaluation


def _render_reports_page() -> None:
    from frontend.reports import render_reports_page

    render_reports_page()


def test_reports_page_requires_owner_before_showing_run_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "frontend.reports.owner_pin_is_configured",
        lambda: False,
    )

    app = AppTest.from_function(_render_reports_page).run()

    assert not app.exception
    assert app.title[0].value == "Multilingual Evaluation Reports"
    assert any("private local demo-owner PIN" in item.value for item in app.warning)
    assert not app.radio
    assert not app.button


def test_reports_page_shows_empty_state_then_latest_saved_report(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("frontend.reports._show_owner_login", lambda: True)
    monkeypatch.setattr(
        "frontend.reports.DEFAULT_REPORTS_DIRECTORY",
        tmp_path,
    )
    monkeypatch.setenv("ORDERPILOT_MANUAL_PROCESSING_ESTIMATE_SECONDS", "120")

    empty_app = AppTest.from_function(_render_reports_page).run()

    assert not empty_app.exception
    assert any(
        "No evaluation report exists yet" in item.value
        for item in empty_app.info
    )

    report = run_and_save_evaluation(
        mode="Demo Mode",
        output_dir=tmp_path,
        manual_baseline_seconds_per_message=120,
    )
    saved_app = AppTest.from_function(_render_reports_page).run()

    assert not saved_app.exception
    metrics = {item.label: item.value for item in saved_app.metric}
    assert metrics["Messages processed"] == str(report.metrics.total_messages)
    assert metrics["Intent accuracy"] == (
        f"{report.metrics.intent_accuracy_percent:.2f}%"
    )
    assert metrics["Language accuracy"] == (
        f"{report.metrics.language_accuracy_percent:.2f}%"
    )
    assert any(
        "Estimated manual baseline" in item.value for item in saved_app.info
    )
    assert len(saved_app.get("plotly_chart")) == 2
    assert len(saved_app.dataframe) == 1
    field_table = saved_app.dataframe[0].value
    assert field_table["Correct"].sum() == report.metrics.correct_field_extractions
    assert field_table["Expected"].sum() == report.metrics.expected_field_extractions
    assert len(saved_app.get("download_button")) == 2
