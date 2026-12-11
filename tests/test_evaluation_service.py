"""Persistence and configuration tests for evaluation reports."""

import csv
import io
import json
from pathlib import Path

import pytest

import backend.services.evaluation_service as evaluation_service
from agent.evaluator import EvaluationConfigurationError
from backend.services.evaluation_service import (
    load_latest_evaluation_report,
    report_csv,
    report_json,
    run_and_save_evaluation,
    run_evaluation,
)


def test_demo_mode_runs_without_credentials_and_exports_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORDERPILOT_AI_API_KEY", raising=False)
    monkeypatch.delenv("ORDERPILOT_AI_MODEL", raising=False)
    monkeypatch.setenv("ORDERPILOT_AI_PROVIDER", "unsupported")
    original_create_engine = evaluation_service.create_database_engine
    requested_urls: list[str] = []

    def create_isolated_engine(database_url: str):
        requested_urls.append(database_url)
        assert database_url == "sqlite:///:memory:"
        return original_create_engine(database_url)

    monkeypatch.setattr(
        evaluation_service, "create_database_engine", create_isolated_engine
    )
    report = run_and_save_evaluation(
        mode="Demo Mode",
        output_dir=tmp_path,
        manual_baseline_seconds_per_message=45,
    )

    json_files = list(tmp_path.glob("evaluation_*.json"))
    csv_files = list(tmp_path.glob("evaluation_*.csv"))
    assert requested_urls == ["sqlite:///:memory:"]
    assert report.requested_mode == "Demo Mode"
    assert report.provider_name == "deterministic_demo"
    assert report.metrics.total_messages == 30
    assert len(json_files) == 1
    assert len(csv_files) == 1
    saved_data = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert saved_data["dataset_message_count"] == 30
    assert saved_data["requested_mode"] == "Demo Mode"
    with csv_files[0].open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    assert len(rows) == 30
    assert any("சாக்லேட்" in row["message"] for row in rows)
    assert load_latest_evaluation_report(tmp_path).run_id == report.run_id


def test_real_ai_without_credentials_fails_without_demo_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORDERPILOT_AI_PROVIDER", "openai_compatible")
    monkeypatch.delenv("ORDERPILOT_AI_API_KEY", raising=False)
    monkeypatch.delenv("ORDERPILOT_AI_MODEL", raising=False)

    with pytest.raises(EvaluationConfigurationError):
        run_evaluation(mode="Real AI")


def test_report_json_and_csv_exports_contain_actual_case_results(
    tmp_path: Path,
) -> None:
    report = run_evaluation(
        mode="Demo Mode",
        manual_baseline_seconds_per_message=30,
    )

    json_text = report_json(report)
    csv_text = report_csv(report)
    json_result = json.loads(json_text)
    csv_rows = list(csv.DictReader(io.StringIO(csv_text)))

    assert json_result["metrics"]["total_messages"] == 30
    assert json_result["requested_mode"] == "Demo Mode"
    assert len(csv_rows) == 30
    assert csv_rows[0]["test_id"] == report.cases[0].test_id
    assert csv_rows[0]["provider_mode"] == "Demo Mode"


def test_latest_report_skips_unreadable_json(tmp_path: Path) -> None:
    (tmp_path / "evaluation_corrupt.json").write_text(
        "{not json", encoding="utf-8"
    )
    report = run_and_save_evaluation(
        mode="Demo Mode",
        output_dir=tmp_path,
    )

    latest = load_latest_evaluation_report(tmp_path)
    assert latest is not None
    assert latest.run_id == report.run_id
