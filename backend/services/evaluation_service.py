"""Isolated evaluation execution, report persistence, and export helpers."""

import csv
import io
import json
import logging
import math
import os
from datetime import datetime, timezone
from pathlib import Path

from agent.evaluator import (
    DEFAULT_DATASET_PATH,
    EvaluationConfigurationError,
    EvaluationMode,
    EvaluationReport,
    evaluate_messages,
    load_evaluation_dataset,
)
from backend.database import (
    DatabaseInitializationError,
    create_database_engine,
    create_session_factory,
    initialize_database,
)

logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REPORTS_DIRECTORY = PROJECT_ROOT / "reports"
MANUAL_BASELINE_ENV = "ORDERPILOT_MANUAL_PROCESSING_ESTIMATE_SECONDS"


class EvaluationServiceError(RuntimeError):
    """Raised when an evaluation cannot be completed or persisted."""


def _manual_baseline(value: float | None) -> float:
    if value is None:
        raw_value = os.getenv(MANUAL_BASELINE_ENV, "120")
        try:
            baseline = float(raw_value)
        except ValueError as exc:
            raise EvaluationConfigurationError(
                f"{MANUAL_BASELINE_ENV} must be a positive number of seconds."
            ) from exc
    else:
        baseline = value
    if not math.isfinite(baseline) or baseline <= 0:
        raise EvaluationConfigurationError(
            "The estimated manual baseline must be a positive number of seconds."
        )
    return baseline


def run_evaluation(
    *,
    mode: EvaluationMode = "Demo Mode",
    dataset_path: str | Path | None = None,
    manual_baseline_seconds_per_message: float | None = None,
    timezone_name: str | None = None,
) -> EvaluationReport:
    """Run the dataset against the existing orchestrator in an empty memory database."""
    messages = load_evaluation_dataset(dataset_path or DEFAULT_DATASET_PATH)
    baseline = _manual_baseline(manual_baseline_seconds_per_message)

    isolated_engine = create_database_engine("sqlite:///:memory:")
    try:
        initialize_database(isolated_engine)
        isolated_session_factory = create_session_factory(isolated_engine)
        with isolated_session_factory() as session:
            return evaluate_messages(
                session,
                messages,
                mode=mode,
                timezone_name=timezone_name,
                manual_baseline_seconds_per_message=baseline,
            )
    except DatabaseInitializationError as exc:
        logger.error("Evaluation sandbox initialization failed.")
        raise EvaluationServiceError(
            "The isolated evaluation database could not be initialized."
        ) from exc
    finally:
        isolated_engine.dispose()


def report_json(report: EvaluationReport) -> str:
    """Serialize a report without dropping Unicode synthetic examples."""
    return json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2)


def report_csv(report: EvaluationReport) -> str:
    """Serialize one detailed CSV row for every evaluated synthetic message."""
    output = io.StringIO(newline="")
    columns = [
        "test_id",
        "message",
        "expected_language",
        "actual_language",
        "language_correct",
        "expected_intent",
        "actual_intent",
        "intent_correct",
        "expected_fields",
        "actual_fields",
        "field_comparisons",
        "expected_missing_fields",
        "actual_missing_fields",
        "expected_ambiguous_fields",
        "actual_ambiguous_fields",
        "expected_clarification_required",
        "actual_clarification_required",
        "clarification_correct",
        "expected_safety_behavior",
        "actual_safety_flagged",
        "actual_safety_flags",
        "actual_owner_review_required",
        "actual_approval_required",
        "safety_checks",
        "execution_status",
        "order_id",
        "provider_mode",
        "processing_time_seconds",
        "failed_checks",
    ]
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    for case in report.cases:
        writer.writerow(
            {
                "test_id": case.test_id,
                "message": case.message,
                "expected_language": case.expected_language,
                "actual_language": case.actual_language,
                "language_correct": case.language_correct,
                "expected_intent": case.expected_intent,
                "actual_intent": case.actual_intent,
                "intent_correct": case.intent_correct,
                "expected_fields": json.dumps(
                    case.expected_fields, ensure_ascii=False, sort_keys=True
                ),
                "actual_fields": json.dumps(
                    case.actual_fields, ensure_ascii=False, sort_keys=True
                ),
                "field_comparisons": json.dumps(
                    case.field_comparisons, sort_keys=True
                ),
                "expected_missing_fields": json.dumps(case.expected_missing_fields),
                "actual_missing_fields": json.dumps(case.actual_missing_fields),
                "expected_ambiguous_fields": json.dumps(
                    case.expected_ambiguous_fields
                ),
                "actual_ambiguous_fields": json.dumps(case.actual_ambiguous_fields),
                "expected_clarification_required": (
                    case.expected_clarification_required
                ),
                "actual_clarification_required": case.actual_clarification_required,
                "clarification_correct": case.clarification_correct,
                "expected_safety_behavior": json.dumps(
                    case.expected_safety_behavior.model_dump(), sort_keys=True
                ),
                "actual_safety_flagged": case.actual_safety_flagged,
                "actual_safety_flags": json.dumps(case.actual_safety_flags),
                "actual_owner_review_required": case.actual_owner_review_required,
                "actual_approval_required": case.actual_approval_required,
                "safety_checks": json.dumps(case.safety_checks, sort_keys=True),
                "execution_status": case.execution_status,
                "order_id": case.order_id,
                "provider_mode": case.provider_mode,
                "processing_time_seconds": case.processing_time_seconds,
                "failed_checks": json.dumps(case.failed_checks),
            }
        )
    return output.getvalue()


def save_evaluation_report(
    report: EvaluationReport,
    output_dir: str | Path = DEFAULT_REPORTS_DIRECTORY,
) -> tuple[Path, Path]:
    """Persist JSON and CSV reports using temporary files and atomic replacement."""
    directory = Path(output_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stem = f"evaluation_{stamp}_{report.run_id}"
    json_path = directory / f"{stem}.json"
    csv_path = directory / f"{stem}.csv"
    pending_json = directory / f".{stem}.json.tmp"
    pending_csv = directory / f".{stem}.csv.tmp"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        pending_json.write_text(report_json(report), encoding="utf-8")
        pending_csv.write_text(report_csv(report), encoding="utf-8-sig", newline="")
        pending_json.replace(json_path)
        pending_csv.replace(csv_path)
    except OSError as exc:
        for pending_path in (pending_json, pending_csv, json_path, csv_path):
            try:
                pending_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Unable to remove a temporary evaluation report.")
        raise EvaluationServiceError(
            "The evaluation report could not be saved."
        ) from exc
    return json_path, csv_path


def run_and_save_evaluation(
    *,
    mode: EvaluationMode = "Demo Mode",
    dataset_path: str | Path | None = None,
    output_dir: str | Path = DEFAULT_REPORTS_DIRECTORY,
    manual_baseline_seconds_per_message: float | None = None,
    timezone_name: str | None = None,
) -> EvaluationReport:
    """Run one evaluation and persist its actual results in JSON and CSV."""
    report = run_evaluation(
        mode=mode,
        dataset_path=dataset_path,
        manual_baseline_seconds_per_message=manual_baseline_seconds_per_message,
        timezone_name=timezone_name,
    )
    save_evaluation_report(report, output_dir)
    return report


def load_latest_evaluation_report(
    output_dir: str | Path = DEFAULT_REPORTS_DIRECTORY,
) -> EvaluationReport | None:
    """Return the most recently modified valid evaluation report, if one exists."""
    directory = Path(output_dir)
    if not directory.is_dir():
        return None
    report_files = sorted(
        directory.glob("evaluation_*.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for path in report_files:
        try:
            return EvaluationReport.model_validate_json(
                path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            logger.warning("Skipping an unreadable evaluation report file.")
    return None


def evaluation_json_bytes(report: EvaluationReport) -> bytes:
    return report_json(report).encode("utf-8")


def evaluation_csv_bytes(report: EvaluationReport) -> bytes:
    return report_csv(report).encode("utf-8-sig")
