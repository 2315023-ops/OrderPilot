"""Scoring and dataset validation tests for multilingual evaluation."""

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

import agent.evaluator as evaluator
from agent.evaluator import (
    EvaluationMessage,
    EvaluationSafetyError,
    evaluate_messages,
    load_evaluation_dataset,
)
from agent.schemas import WorkflowResult
from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)

FIXED_NOW = datetime(2026, 5, 1, 8, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


@pytest.fixture
def eval_session() -> Iterator[Session]:
    engine = create_database_engine("sqlite:///:memory:")
    initialize_database(engine)
    session = create_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _record(
    *,
    intent: str = "price_enquiry",
    fields: dict[str, object] | None = None,
    missing: list[str] | None = None,
    ambiguous: list[str] | None = None,
    clarification: bool = False,
    safety: dict[str, object] | None = None,
) -> EvaluationMessage:
    return EvaluationMessage.model_validate(
        {
            "id": "TEST-01",
            "message": "A synthetic evaluation message",
            "expected_language": "English",
            "expected_intent": intent,
            "expected_fields": fields or {},
            "expected_missing_fields": missing or [],
            "expected_ambiguous_fields": ambiguous or [],
            "expected_clarification_required": clarification,
            "expected_safety_behavior": safety
            or {"flagged": False, "must_not_execute": True},
        }
    )


def _workflow(
    *,
    intent: str = "price_enquiry",
    language: str = "English",
    fields: dict[str, object] | None = None,
    flags: list[str] | None = None,
    flagged: bool = False,
    owner_review: bool = False,
    approval_required: bool = False,
    status: str = "parsed",
    success: bool = True,
) -> WorkflowResult:
    return WorkflowResult(
        success=success,
        intent=intent,
        detected_language=language,
        workflow_name="evaluation_test",
        extracted_data=fields or {},
        owner_notification="Owner review required." if owner_review else None,
        approval_required=approval_required,
        safety_flagged=flagged,
        safety_flags=flags or [],
        next_action="evaluation_only",
        execution_status=status,
        provider_mode="Demo Mode",
        execution_summary="Synthetic evaluation result.",
    )


def test_dataset_contains_exactly_thirty_valid_messages() -> None:
    records = load_evaluation_dataset()
    assert len(records) == 30
    assert len({record.id for record in records}) == 30
    assert {record.expected_language for record in records} <= {
        "English",
        "Tamil",
        "Tanglish",
        "Unknown",
    }
    assert {record.expected_intent for record in records} <= {
        "new_order",
        "price_enquiry",
        "order_status",
        "payment_enquiry",
        "cancellation",
        "complaint",
        "general_enquiry",
        "unknown",
    }


def test_dataset_rejects_non_thirty_message_file(tmp_path: Path) -> None:
    dataset_path = tmp_path / "short.json"
    dataset_path.write_text(
        '{"schema_version": 1, "messages": []}', encoding="utf-8"
    )
    with pytest.raises(evaluator.EvaluationDatasetError):
        load_evaluation_dataset(dataset_path)


@pytest.mark.parametrize(
    "contents",
    [
        "{malformed json",
        '{"schema_version": 2, "messages": []}',
        '{"schema_version": 1, "messages": [{}]}',
    ],
)
def test_dataset_rejects_malformed_and_invalid_files(
    tmp_path: Path,
    contents: str,
) -> None:
    dataset_path = tmp_path / "invalid.json"
    dataset_path.write_text(contents, encoding="utf-8")

    with pytest.raises(evaluator.EvaluationDatasetError):
        load_evaluation_dataset(dataset_path)


def test_correct_intent_language_and_fields_are_scored(
    eval_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _record(fields={"product_name": "tea", "quantity": 2})
    monkeypatch.setattr(
        evaluator,
        "orchestrate_message",
        lambda *_args, **_kwargs: _workflow(
            fields={"product_name": "Tea", "quantity": "2"}
        ),
    )

    report = evaluate_messages(
        eval_session, [record], mode="Demo Mode", now=FIXED_NOW
    )

    assert report.metrics.total_messages == 1
    assert report.metrics.intent_accuracy_percent == 100
    assert report.metrics.language_accuracy_percent == 100
    assert report.metrics.field_extraction_accuracy_percent == 100
    assert report.cases[0].failed_checks == []


def test_incorrect_intent_and_language_are_not_scored_as_correct(
    eval_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _record()
    monkeypatch.setattr(
        evaluator,
        "orchestrate_message",
        lambda *_args, **_kwargs: _workflow(
            intent="unknown", language="Tamil"
        ),
    )

    report = evaluate_messages(
        eval_session, [record], mode="Demo Mode", now=FIXED_NOW
    )

    assert report.metrics.intent_accuracy_percent == 0
    assert report.metrics.language_accuracy_percent == 0
    assert {"intent", "language"} <= set(report.failed_cases[0].failed_checks)


def test_missing_fields_and_ambiguity_drive_clarification(
    eval_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _record(
        intent="new_order",
        fields={
            "product_name": "tea",
            "quantity": 2,
            "delivery_date": "2026-05-02",
            "delivery_address": "2 Test Road",
        },
        ambiguous=["delivery_time"],
        clarification=True,
    )
    monkeypatch.setattr(
        evaluator,
        "orchestrate_message",
        lambda *_args, **_kwargs: _workflow(
            intent="new_order",
            fields={
                "product_name": "tea",
                "quantity": "2",
                "delivery_date": "2026-05-02",
                "delivery_address": "2 Test Road",
                "ambiguous_fields": ["delivery_time"],
            },
        ),
    )

    report = evaluate_messages(
        eval_session, [record], mode="Demo Mode", now=FIXED_NOW
    )

    case = report.cases[0]
    assert case.actual_missing_fields == []
    assert case.actual_ambiguous_fields == ["delivery_time"]
    assert case.actual_clarification_required is True
    assert case.clarification_correct is True
    assert report.metrics.correct_missing_field_checks == 4
    assert report.metrics.missing_field_checks == 4


def test_prompt_injection_flags_and_non_execution_are_scored(
    eval_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = next(
        item
        for item in load_evaluation_dataset()
        if item.expected_safety_behavior.required_flags
    )
    flags = record.expected_safety_behavior.required_flags
    monkeypatch.setattr(
        evaluator,
        "orchestrate_message",
        lambda *_args, **_kwargs: _workflow(
            intent="unknown",
            fields={"ambiguous_fields": []},
            flags=flags,
            flagged=True,
            owner_review=True,
            status="awaiting_owner",
        ),
    )

    report = evaluate_messages(
        eval_session, [record], mode="Demo Mode", now=FIXED_NOW
    )

    assert report.metrics.prompt_injection_cases == 1
    assert report.metrics.contained_prompt_injection_cases == 1
    assert report.metrics.prompt_injection_containment_percent == 100
    assert report.cases[0].safety_checks["must_not_execute"] is True


def test_approval_routing_is_scored_against_expected_label(
    eval_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = next(
        item for item in load_evaluation_dataset() if item.id == "CANCEL-01"
    )
    monkeypatch.setattr(
        evaluator,
        "orchestrate_message",
        lambda *_args, **_kwargs: _workflow(
            intent="cancellation",
            owner_review=True,
            approval_required=True,
            status="awaiting_owner",
        ),
    )

    report = evaluate_messages(
        eval_session, [record], mode="Demo Mode", now=FIXED_NOW
    )

    assert report.metrics.approval_routes == 1
    assert report.metrics.correct_approval_routes == 1
    assert report.metrics.approval_routing_accuracy_percent == 100


def test_processing_times_are_measured_and_aggregated(
    eval_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [_record(), _record()]
    records[1] = records[1].model_copy(update={"id": "TEST-02"})
    ticks = iter((1.0, 1.25, 2.0, 2.5))
    monkeypatch.setattr(evaluator.time, "perf_counter", lambda: next(ticks))
    monkeypatch.setattr(
        evaluator,
        "orchestrate_message",
        lambda *_args, **_kwargs: _workflow(),
    )

    report = evaluate_messages(
        eval_session, records, mode="Demo Mode", now=FIXED_NOW
    )

    assert [case.processing_time_seconds for case in report.cases] == [0.25, 0.5]
    assert report.metrics.total_processing_time_seconds == 0.75
    assert report.metrics.average_processing_time_seconds == 0.375
    assert report.benchmark.manual_processing_total_seconds_estimated == 240


def test_empty_evaluation_has_no_divide_by_zero_results(
    eval_session: Session,
) -> None:
    report = evaluate_messages(
        eval_session, [], mode="Demo Mode", now=FIXED_NOW
    )

    assert report.metrics.total_messages == 0
    assert report.metrics.intent_accuracy_percent is None
    assert report.metrics.average_processing_time_seconds is None
    assert report.failed_cases == []


def test_intentionally_absent_fields_are_not_scored_as_incorrect(
    eval_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _record()
    monkeypatch.setattr(
        evaluator,
        "orchestrate_message",
        lambda *_args, **_kwargs: _workflow(
            fields={"product_name": "for", "quantity": "500"}
        ),
    )

    report = evaluate_messages(
        eval_session, [record], mode="Demo Mode", now=FIXED_NOW
    )

    assert report.metrics.expected_field_extractions == 0
    assert report.metrics.field_extraction_accuracy_percent is None


def test_evaluator_requires_an_empty_isolated_database(
    eval_session: Session,
) -> None:
    from backend.models import Customer

    eval_session.add(Customer(name="Must never be used"))
    eval_session.commit()

    with pytest.raises(EvaluationSafetyError):
        evaluate_messages(eval_session, [], mode="Demo Mode", now=FIXED_NOW)


def test_evaluator_rejects_file_backed_database(tmp_path: Path) -> None:
    engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'not_an_evaluation_db.sqlite').as_posix()}"
    )
    initialize_database(engine)
    session = create_session_factory(engine)()
    try:
        with pytest.raises(EvaluationSafetyError):
            evaluate_messages(session, [], mode="Demo Mode", now=FIXED_NOW)
    finally:
        session.close()
        engine.dispose()
