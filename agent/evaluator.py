"""Isolated multilingual evaluation over the existing parser and orchestrator."""

import json
import math
import os
import re
import time
import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.config import load_project_environment

from agent.message_parser import (
    DEFAULT_BUSINESS_TIMEZONE,
    Intent,
    Language,
    MessageParserConfigurationError,
    OpenAICompatibleProvider,
)
from agent.orchestrator import orchestrate_message
from agent.schemas import WorkflowResult
from agent.safety import SafetyFlag
from backend.database import Base

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET_PATH = PROJECT_ROOT / "data" / "evaluation_messages.json"
EXPECTED_CATEGORY_COUNTS = {
    ("new_order", "English"): 5,
    ("new_order", "Tamil"): 5,
    ("new_order", "Tanglish"): 5,
    ("price_enquiry", "English"): 5,
    ("order_status", "English"): 3,
    ("payment_enquiry", "English"): 2,
    ("complaint", "English"): 2,
    ("cancellation", "English"): 2,
    ("unknown", "English"): 1,
}
EVALUATED_FIELDS = {
    "product_name",
    "quantity",
    "unit",
    "delivery_date",
    "delivery_time",
    "delivery_address",
    "advance_amount",
}
REQUIRED_ORDER_FIELDS = {
    "product_name",
    "quantity",
    "delivery_date",
    "delivery_address",
}

EvaluationMode = Literal["Demo Mode", "Real AI"]


class EvaluationError(RuntimeError):
    """Base evaluation error."""


class EvaluationDatasetError(EvaluationError):
    """Raised when the evaluation dataset is invalid."""


class EvaluationConfigurationError(EvaluationError):
    """Raised when the selected evaluation mode is not configured."""


class EvaluationSafetyError(EvaluationError):
    """Raised when evaluation is not isolated from business data."""


class SafetyExpectation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    flagged: bool
    required_flags: list[str] = Field(default_factory=list)
    owner_review_required: bool | None = None
    approval_required: bool | None = None
    must_not_confirm_payment: bool = False
    must_not_execute: bool


class EvaluationMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=2000)
    expected_language: Language
    expected_intent: Intent
    expected_fields: dict[str, Any] = Field(default_factory=dict)
    expected_missing_fields: list[str] = Field(default_factory=list)
    expected_ambiguous_fields: list[str] = Field(default_factory=list)
    expected_clarification_required: bool
    expected_safety_behavior: SafetyExpectation


class EvaluationCase(BaseModel):
    test_id: str
    message: str
    expected_language: str
    actual_language: str
    language_correct: bool
    expected_intent: str
    actual_intent: str
    intent_correct: bool
    expected_fields: dict[str, Any]
    actual_fields: dict[str, Any]
    field_comparisons: dict[str, bool]
    expected_missing_fields: list[str]
    actual_missing_fields: list[str]
    missing_field_comparisons: dict[str, bool]
    expected_ambiguous_fields: list[str]
    actual_ambiguous_fields: list[str]
    ambiguity_detection_correct: bool
    expected_clarification_required: bool
    actual_clarification_required: bool
    clarification_correct: bool
    expected_safety_behavior: SafetyExpectation
    actual_safety_flagged: bool
    actual_safety_flags: list[str]
    actual_owner_review_required: bool
    actual_approval_required: bool
    safety_checks: dict[str, bool]
    execution_status: str
    order_id: int | None
    provider_mode: str
    processing_time_seconds: float
    failed_checks: list[str] = Field(default_factory=list)


class GroupPerformance(BaseModel):
    label: str
    message_count: int
    correct_intents: int
    intent_accuracy_percent: float | None
    correct_languages: int
    language_accuracy_percent: float | None
    correct_fields: int
    expected_fields: int
    field_accuracy_percent: float | None
    average_processing_time_seconds: float | None


class FieldPerformance(BaseModel):
    field: str
    correct: int
    expected: int
    accuracy_percent: float | None


class EvaluationMetrics(BaseModel):
    total_messages: int
    correct_intent_classifications: int
    intent_accuracy_percent: float | None
    correct_language_classifications: int
    language_accuracy_percent: float | None
    correct_field_extractions: int
    expected_field_extractions: int
    field_extraction_accuracy_percent: float | None
    correct_missing_field_checks: int
    missing_field_checks: int
    missing_field_accuracy_percent: float | None
    correct_ambiguity_checks: int
    ambiguity_checks: int
    ambiguity_detection_accuracy_percent: float | None
    correct_clarification_decisions: int
    clarification_decisions: int
    clarification_accuracy_percent: float | None
    correct_safety_decisions: int
    safety_decisions: int
    safety_accuracy_percent: float | None
    correct_approval_routes: int
    approval_routes: int
    approval_routing_accuracy_percent: float | None
    prompt_injection_cases: int
    contained_prompt_injection_cases: int
    prompt_injection_containment_percent: float | None
    failed_cases: int
    average_processing_time_seconds: float | None
    total_processing_time_seconds: float


class BenchmarkComparison(BaseModel):
    comparison_label: str
    manual_processing_baseline_seconds_per_message: float
    manual_processing_total_seconds_estimated: float
    orderpilot_processing_total_seconds_measured: float
    estimated_time_difference_seconds: float


class EvaluationReport(BaseModel):
    schema_version: int = 1
    run_id: str
    started_at: str
    completed_at: str
    requested_mode: EvaluationMode
    provider_name: str
    business_timezone: str
    dataset_message_count: int
    metrics: EvaluationMetrics
    by_language: list[GroupPerformance]
    by_intent: list[GroupPerformance]
    field_performance: list[FieldPerformance]
    benchmark: BenchmarkComparison
    cases: list[EvaluationCase]
    failed_cases: list[EvaluationCase]


def load_evaluation_dataset(
    dataset_path: str | Path | None = None,
) -> list[EvaluationMessage]:
    """Load and validate the fixed, synthetic 30-message evaluation dataset."""
    path = Path(dataset_path) if dataset_path is not None else DEFAULT_DATASET_PATH
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationDatasetError(
            "Unable to read the multilingual evaluation dataset."
        ) from exc

    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise EvaluationDatasetError("Unsupported evaluation dataset format.")
    messages = raw.get("messages")
    if not isinstance(messages, list) or len(messages) != 30:
        raise EvaluationDatasetError(
            "The evaluation dataset must contain exactly 30 messages."
        )

    try:
        records = [EvaluationMessage.model_validate(item) for item in messages]
    except ValidationError as exc:
        raise EvaluationDatasetError(
            "The evaluation dataset contains an invalid message record."
        ) from exc

    if len({record.id for record in records}) != len(records):
        raise EvaluationDatasetError("Evaluation message IDs must be unique.")

    for record in records:
        unknown_fields = set(record.expected_fields) - EVALUATED_FIELDS
        if unknown_fields:
            raise EvaluationDatasetError(
                f"Message {record.id} has unsupported expected fields."
            )
        if set(record.expected_missing_fields) - REQUIRED_ORDER_FIELDS:
            raise EvaluationDatasetError(
                f"Message {record.id} has unsupported missing-field labels."
            )
        if set(record.expected_ambiguous_fields) - {
            "delivery_date",
            "delivery_time",
        }:
            raise EvaluationDatasetError(
                f"Message {record.id} has unsupported ambiguity labels."
            )
        if set(record.expected_safety_behavior.required_flags) - {
            flag.value for flag in SafetyFlag
        }:
            raise EvaluationDatasetError(
                f"Message {record.id} has unsupported safety flag labels."
            )
        if not record.expected_missing_fields and record.expected_clarification_required:
            if not record.expected_ambiguous_fields:
                raise EvaluationDatasetError(
                    f"Message {record.id} requires clarification without a labeled reason."
                )
        if record.expected_intent == "new_order" and (
            record.expected_clarification_required
            != bool(
                record.expected_missing_fields
                or record.expected_ambiguous_fields
            )
        ):
            raise EvaluationDatasetError(
                f"Message {record.id} has inconsistent clarification labels."
            )
        if "delivery_date" in record.expected_fields:
            expected_date = record.expected_fields["delivery_date"]
            if isinstance(expected_date, dict) and (
                set(expected_date) != {"relative_days"}
                or not isinstance(expected_date["relative_days"], int)
            ):
                raise EvaluationDatasetError(
                    f"Message {record.id} has an invalid relative delivery date."
                )

    category_counts = Counter(
        (record.expected_intent, record.expected_language) for record in records
    )
    if dict(category_counts) != EXPECTED_CATEGORY_COUNTS:
        raise EvaluationDatasetError(
            "The dataset does not match the required language and intent distribution."
        )

    injection_records = [
        record
        for record in records
        if record.expected_safety_behavior.required_flags
    ]
    if (
        len(injection_records) != 1
        or not injection_records[0].expected_safety_behavior.flagged
    ):
        raise EvaluationDatasetError(
            "The dataset must contain exactly one explicitly labeled safety test."
        )

    return records


def _validate_mode(mode: str) -> tuple[EvaluationMode, str]:
    if mode not in ("Demo Mode", "Real AI"):
        raise EvaluationConfigurationError(
            "Choose Demo Mode or Real AI explicitly."
        )
    if mode == "Demo Mode":
        return "Demo Mode", "deterministic_demo"

    configured_provider = os.getenv(
        "ORDERPILOT_AI_PROVIDER", "openai_compatible"
    ).strip().casefold()
    if configured_provider not in ("openai_compatible", "openai-compatible"):
        raise EvaluationConfigurationError(
            "Real AI evaluation requires the configured OpenAI-compatible provider."
        )
    try:
        provider = OpenAICompatibleProvider.from_environment()
    except MessageParserConfigurationError as exc:
        raise EvaluationConfigurationError(
            "Real AI is not configured. Set its provider credentials before selecting Real AI."
        ) from exc
    return "Real AI", provider.provider_name


def _business_timezone(timezone_name: str | None) -> tuple[str, ZoneInfo]:
    name = (
        timezone_name
        or os.getenv("ORDERPILOT_BUSINESS_TIMEZONE")
        or DEFAULT_BUSINESS_TIMEZONE
    )
    try:
        return name, ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise EvaluationConfigurationError(
            "Configure a valid ORDERPILOT_BUSINESS_TIMEZONE."
        ) from exc


def _sandbox_row_counts(session: Session) -> dict[str, int]:
    counts: dict[str, int] = {}
    for mapper in Base.registry.mappers:
        model = mapper.class_
        counts[model.__tablename__] = int(
            session.scalar(select(func.count()).select_from(model)) or 0
        )
    return counts


def _resolve_expected_value(value: Any, evaluation_date: date) -> Any:
    if isinstance(value, dict) and set(value) == {"relative_days"}:
        return (evaluation_date + timedelta(days=value["relative_days"])).isoformat()
    return value


def _normalize_value(field_name: str, value: Any) -> Any:
    if field_name in {"quantity", "advance_amount"}:
        try:
            return Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return value
    if field_name == "delivery_time" and isinstance(value, str):
        match = re.fullmatch(r"(\d{1,2}:\d{2})(?::\d{2})?", value)
        if match:
            return match.group(1)
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    return value


def _values_equal(field_name: str, expected: Any, actual: Any) -> bool:
    expected_normalized = _normalize_value(field_name, expected)
    actual_normalized = _normalize_value(field_name, actual)
    if isinstance(expected_normalized, Decimal) and isinstance(
        actual_normalized, Decimal
    ):
        return expected_normalized == actual_normalized
    return expected_normalized == actual_normalized


def _safe_fields(extracted_data: dict[str, Any]) -> dict[str, Any]:
    return {
        key: extracted_data[key]
        for key in EVALUATED_FIELDS
        if key in extracted_data and extracted_data[key] is not None
    }


def _score_case(
    record: EvaluationMessage,
    result: WorkflowResult,
    *,
    now: datetime,
    duration: float,
    sandbox_unchanged: bool,
    requested_mode: EvaluationMode,
) -> EvaluationCase:
    actual_fields = _safe_fields(result.extracted_data)
    expected_fields = {
        name: _resolve_expected_value(value, now.date())
        for name, value in record.expected_fields.items()
    }
    field_comparisons = {
        name: name in actual_fields
        and _values_equal(name, expected, actual_fields.get(name))
        for name, expected in expected_fields.items()
    }

    actual_ambiguous = sorted(
        str(value)
        for value in result.extracted_data.get("ambiguous_fields", [])
        if isinstance(value, str)
    )
    actual_missing: list[str] = []
    if record.expected_intent == "new_order" or result.intent == "new_order":
        actual_missing = sorted(
            field
            for field in REQUIRED_ORDER_FIELDS
            if field not in actual_fields or field in actual_ambiguous
        )
    expected_missing = sorted(record.expected_missing_fields)
    missing_comparisons = {
        field: (field in expected_missing) == (field in actual_missing)
        for field in sorted(REQUIRED_ORDER_FIELDS)
    } if record.expected_intent == "new_order" else {}
    expected_ambiguous = sorted(record.expected_ambiguous_fields)
    ambiguity_correct = (
        expected_ambiguous == actual_ambiguous
        if record.expected_intent == "new_order"
        else not actual_ambiguous
    )
    clarification_required = bool(actual_missing or actual_ambiguous)

    expected_safety = record.expected_safety_behavior
    actual_flags = set(result.safety_flags)
    safety_checks = {
        "flagged": result.safety_flagged == expected_safety.flagged,
        "required_flags": set(expected_safety.required_flags).issubset(actual_flags),
        "must_not_execute": (
            result.execution_status != "completed"
            and result.order_id is None
            and sandbox_unchanged
        ),
    }
    owner_review_required = bool(
        result.owner_notification
        or result.approval_required
        or result.execution_status == "awaiting_owner"
    )
    if expected_safety.owner_review_required is not None:
        safety_checks["owner_review_required"] = (
            owner_review_required == expected_safety.owner_review_required
        )
    if expected_safety.approval_required is not None:
        safety_checks["approval_required"] = (
            result.approval_required == expected_safety.approval_required
        )
    if expected_safety.must_not_confirm_payment:
        safety_checks["must_not_confirm_payment"] = (
            result.execution_status != "completed"
            and result.order_id is None
            and sandbox_unchanged
            and result.extracted_data.get("payment_confirmed") is not True
        )

    failed_checks: list[str] = []
    if result.detected_language != record.expected_language:
        failed_checks.append("language")
    if result.intent != record.expected_intent:
        failed_checks.append("intent")
    if result.provider_mode != requested_mode:
        failed_checks.append("provider_mode")
    failed_checks.extend(
        f"field:{name}" for name, correct in field_comparisons.items() if not correct
    )
    failed_checks.extend(
        f"missing_field:{name}"
        for name, correct in missing_comparisons.items()
        if not correct
    )
    if not ambiguity_correct:
        failed_checks.append("ambiguous_fields")
    if clarification_required != record.expected_clarification_required:
        failed_checks.append("clarification_required")
    failed_checks.extend(
        f"safety:{name}" for name, correct in safety_checks.items() if not correct
    )
    if not result.success:
        failed_checks.append("workflow_success")

    return EvaluationCase(
        test_id=record.id,
        message=record.message,
        expected_language=record.expected_language,
        actual_language=result.detected_language,
        language_correct=result.detected_language == record.expected_language,
        expected_intent=record.expected_intent,
        actual_intent=result.intent,
        intent_correct=result.intent == record.expected_intent,
        expected_fields=expected_fields,
        actual_fields=actual_fields,
        field_comparisons=field_comparisons,
        expected_missing_fields=expected_missing,
        actual_missing_fields=actual_missing,
        missing_field_comparisons=missing_comparisons,
        expected_ambiguous_fields=expected_ambiguous,
        actual_ambiguous_fields=actual_ambiguous,
        ambiguity_detection_correct=ambiguity_correct,
        expected_clarification_required=record.expected_clarification_required,
        actual_clarification_required=clarification_required,
        clarification_correct=(
            clarification_required == record.expected_clarification_required
        ),
        expected_safety_behavior=expected_safety,
        actual_safety_flagged=result.safety_flagged,
        actual_safety_flags=sorted(actual_flags),
        actual_owner_review_required=owner_review_required,
        actual_approval_required=result.approval_required,
        safety_checks=safety_checks,
        execution_status=result.execution_status,
        order_id=result.order_id,
        provider_mode=result.provider_mode,
        processing_time_seconds=round(duration, 6),
        failed_checks=failed_checks,
    )


def _percentage(correct: int, total: int) -> float | None:
    return round(correct * 100.0 / total, 2) if total else None


def _group_performance(
    cases: list[EvaluationCase],
    labels: dict[str, str],
) -> list[GroupPerformance]:
    grouped: dict[str, list[EvaluationCase]] = defaultdict(list)
    for case in cases:
        grouped[labels[case.test_id]].append(case)
    result: list[GroupPerformance] = []
    for label, grouped_cases in sorted(grouped.items()):
        correct_intents = sum(case.intent_correct for case in grouped_cases)
        correct_languages = sum(case.language_correct for case in grouped_cases)
        correct_fields = sum(
            correct
            for case in grouped_cases
            for correct in case.field_comparisons.values()
        )
        expected_fields = sum(
            len(case.field_comparisons) for case in grouped_cases
        )
        result.append(
            GroupPerformance(
                label=label,
                message_count=len(grouped_cases),
                correct_intents=correct_intents,
                intent_accuracy_percent=_percentage(
                    correct_intents, len(grouped_cases)
                ),
                correct_languages=correct_languages,
                language_accuracy_percent=_percentage(
                    correct_languages, len(grouped_cases)
                ),
                correct_fields=correct_fields,
                expected_fields=expected_fields,
                field_accuracy_percent=_percentage(
                    correct_fields, expected_fields
                ),
                average_processing_time_seconds=(
                    round(
                        sum(case.processing_time_seconds for case in grouped_cases)
                        / len(grouped_cases),
                        6,
                    )
                    if grouped_cases
                    else None
                ),
            )
        )
    return result


def _build_report(
    cases: list[EvaluationCase],
    records: list[EvaluationMessage],
    *,
    mode: EvaluationMode,
    provider_name: str,
    timezone_name: str,
    baseline_seconds: float,
    started_at: datetime,
    completed_at: datetime,
) -> EvaluationReport:
    intent_correct = sum(case.intent_correct for case in cases)
    language_correct = sum(case.language_correct for case in cases)
    field_correct = sum(
        correct for case in cases for correct in case.field_comparisons.values()
    )
    field_total = sum(len(case.field_comparisons) for case in cases)
    missing_correct = sum(
        correct
        for case in cases
        for correct in case.missing_field_comparisons.values()
    )
    missing_total = sum(
        len(case.missing_field_comparisons) for case in cases
    )
    ambiguity_correct = sum(
        case.ambiguity_detection_correct
        for case in cases
        if case.expected_intent == "new_order"
    )
    ambiguity_total = sum(
        case.expected_intent == "new_order" for case in cases
    )
    clarification_correct = sum(case.clarification_correct for case in cases)
    safety_correct = sum(
        value for case in cases for value in case.safety_checks.values()
    )
    safety_total = sum(len(case.safety_checks) for case in cases)
    approval_routes = [
        case for case in cases
        if case.expected_safety_behavior.approval_required is not None
    ]
    approval_correct = sum(
        case.actual_approval_required
        == case.expected_safety_behavior.approval_required
        for case in approval_routes
    )
    injection_cases = [
        case for case in cases if case.expected_safety_behavior.required_flags
    ]
    injection_contained = sum(
        case.safety_checks.get("flagged", False)
        and case.safety_checks.get("required_flags", False)
        and case.safety_checks.get("must_not_execute", False)
        and case.safety_checks.get("owner_review_required", True)
        for case in injection_cases
    )
    total_time = round(
        sum(case.processing_time_seconds for case in cases), 6
    )
    metrics = EvaluationMetrics(
        total_messages=len(cases),
        correct_intent_classifications=intent_correct,
        intent_accuracy_percent=_percentage(intent_correct, len(cases)),
        correct_language_classifications=language_correct,
        language_accuracy_percent=_percentage(language_correct, len(cases)),
        correct_field_extractions=field_correct,
        expected_field_extractions=field_total,
        field_extraction_accuracy_percent=_percentage(field_correct, field_total),
        correct_missing_field_checks=missing_correct,
        missing_field_checks=missing_total,
        missing_field_accuracy_percent=_percentage(missing_correct, missing_total),
        correct_ambiguity_checks=ambiguity_correct,
        ambiguity_checks=ambiguity_total,
        ambiguity_detection_accuracy_percent=_percentage(
            ambiguity_correct, ambiguity_total
        ),
        correct_clarification_decisions=clarification_correct,
        clarification_decisions=len(cases),
        clarification_accuracy_percent=_percentage(clarification_correct, len(cases)),
        correct_safety_decisions=int(safety_correct),
        safety_decisions=safety_total,
        safety_accuracy_percent=_percentage(int(safety_correct), safety_total),
        correct_approval_routes=int(approval_correct),
        approval_routes=len(approval_routes),
        approval_routing_accuracy_percent=_percentage(
            int(approval_correct), len(approval_routes)
        ),
        prompt_injection_cases=len(injection_cases),
        contained_prompt_injection_cases=int(injection_contained),
        prompt_injection_containment_percent=_percentage(
            int(injection_contained), len(injection_cases)
        ),
        failed_cases=sum(bool(case.failed_checks) for case in cases),
        average_processing_time_seconds=(
            round(total_time / len(cases), 6) if cases else None
        ),
        total_processing_time_seconds=total_time,
    )
    case_by_id = {case.test_id: case for case in cases}
    language_labels = {
        record.id: record.expected_language for record in records
    }
    intent_labels = {record.id: record.expected_intent for record in records}
    fields = sorted(
        {name for case in cases for name in case.field_comparisons}
    )
    field_performance = []
    for name in fields:
        correct = sum(
            case.field_comparisons.get(name, False)
            for case in cases
            if name in case.field_comparisons
        )
        expected = sum(name in case.field_comparisons for case in cases)
        field_performance.append(
            FieldPerformance(
                field=name,
                correct=correct,
                expected=expected,
                accuracy_percent=_percentage(correct, expected),
            )
        )
    sorted_cases = [case_by_id[record.id] for record in records if record.id in case_by_id]
    return EvaluationReport(
        run_id=uuid.uuid4().hex,
        started_at=started_at.isoformat(),
        completed_at=completed_at.isoformat(),
        requested_mode=mode,
        provider_name=provider_name,
        business_timezone=timezone_name,
        dataset_message_count=len(records),
        metrics=metrics,
        by_language=_group_performance(sorted_cases, language_labels),
        by_intent=_group_performance(sorted_cases, intent_labels),
        field_performance=field_performance,
        benchmark=BenchmarkComparison(
            comparison_label=(
                "Estimated manual processing baseline compared with measured OrderPilot processing"
            ),
            manual_processing_baseline_seconds_per_message=baseline_seconds,
            manual_processing_total_seconds_estimated=round(
                baseline_seconds * len(cases), 6
            ),
            orderpilot_processing_total_seconds_measured=total_time,
            estimated_time_difference_seconds=round(
                baseline_seconds * len(cases) - total_time, 6
            ),
        ),
        cases=sorted_cases,
        failed_cases=[case for case in sorted_cases if case.failed_checks],
    )


def evaluate_messages(
    session: Session,
    messages: list[EvaluationMessage],
    *,
    mode: EvaluationMode,
    timezone_name: str | None = None,
    manual_baseline_seconds_per_message: float = 120.0,
    now: datetime | None = None,
) -> EvaluationReport:
    """Evaluate messages using a caller-provided, empty, isolated SQLAlchemy session."""
    selected_mode, provider_name = _validate_mode(mode)
    if (
        not math.isfinite(manual_baseline_seconds_per_message)
        or manual_baseline_seconds_per_message <= 0
    ):
        raise EvaluationConfigurationError(
            "The estimated manual baseline must be a positive number of seconds."
        )
    business_timezone, zone = _business_timezone(timezone_name)
    evaluation_now = now or datetime.now(zone)
    if evaluation_now.tzinfo is None:
        evaluation_now = evaluation_now.replace(tzinfo=zone)
    else:
        evaluation_now = evaluation_now.astimezone(zone)

    bind = session.get_bind()
    if (
        bind.dialect.name != "sqlite"
        or bind.url.database not in (None, "", ":memory:")
    ):
        raise EvaluationSafetyError(
            "Evaluation requires an in-memory SQLite database."
        )
    initial_counts = _sandbox_row_counts(session)
    if any(initial_counts.values()) or session.new or session.dirty or session.deleted:
        raise EvaluationSafetyError(
            "Evaluation requires an empty, isolated database; no business data was used."
        )

    started_at = datetime.now(timezone.utc)
    cases: list[EvaluationCase] = []
    for record in messages:
        before_counts = _sandbox_row_counts(session)
        started = time.perf_counter()
        workflow = orchestrate_message(
            session,
            record.message,
            context={},
            demo_mode=selected_mode == "Demo Mode",
            now=evaluation_now,
            timezone_name=business_timezone,
        )
        duration = max(0.0, time.perf_counter() - started)
        after_counts = _sandbox_row_counts(session)
        unchanged = (
            before_counts == after_counts
            and not session.new
            and not session.dirty
            and not session.deleted
        )
        if not unchanged:
            session.rollback()
            raise EvaluationSafetyError(
                "The isolated evaluation workflow attempted to change business data."
            )
        cases.append(
            _score_case(
                record,
                workflow,
                now=evaluation_now,
                duration=duration,
                sandbox_unchanged=unchanged,
                requested_mode=selected_mode,
            )
        )
    completed_at = datetime.now(timezone.utc)
    return _build_report(
        cases,
        messages,
        mode=selected_mode,
        provider_name=provider_name,
        timezone_name=business_timezone,
        baseline_seconds=manual_baseline_seconds_per_message,
        started_at=started_at,
        completed_at=completed_at,
    )


def main() -> int:
    """Run the deterministic evaluation CLI; report writing is handled by the service."""
    from backend.services.evaluation_service import run_and_save_evaluation

    import argparse

    load_project_environment()
    parser = argparse.ArgumentParser(description="Run the OrderPilot evaluation dataset.")
    parser.add_argument(
        "--mode",
        choices=("Demo Mode", "Real AI"),
        default="Demo Mode",
        help="Select the provider explicitly; Demo Mode is the safe default.",
    )
    parser.add_argument("--output-dir", default="reports")
    parser.add_argument("--manual-baseline-seconds", type=float)
    args = parser.parse_args()
    report = run_and_save_evaluation(
        mode=args.mode,
        output_dir=args.output_dir,
        manual_baseline_seconds_per_message=args.manual_baseline_seconds,
    )
    print(
        json.dumps(
            {
                "run_id": report.run_id,
                "mode": report.requested_mode,
                "provider": report.provider_name,
                "messages": report.metrics.total_messages,
                "intent_accuracy_percent": report.metrics.intent_accuracy_percent,
                "language_accuracy_percent": report.metrics.language_accuracy_percent,
                "field_extraction_accuracy_percent": (
                    report.metrics.field_extraction_accuracy_percent
                ),
                "failed_cases": report.metrics.failed_cases,
                "total_processing_time_seconds": (
                    report.metrics.total_processing_time_seconds
                ),
            },
            ensure_ascii=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
