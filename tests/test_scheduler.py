from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from automation import scheduler
from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from backend.models import (
    AgentSetting,
    AuditLog,
    AutomationJobRun,
    AutomationSchedulerState,
    DailyBusinessSummaryRecord,
)
from backend.services.authorization_service import authenticate_demo_owner


@pytest.fixture
def db_engine(tmp_path) -> Iterator[Engine]:
    engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'scheduler.sqlite3').as_posix()}"
    )
    initialize_database(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def session_factory(db_engine: Engine):
    return create_session_factory(db_engine)


@pytest.fixture
def db_session(session_factory) -> Iterator[Session]:
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ORDERPILOT_DEMO_OWNER_PIN", "scheduler-test-owner")
    return authenticate_demo_owner("scheduler-test-owner")


@pytest.fixture(autouse=True)
def stop_background_scheduler():
    scheduler.stop_scheduler(wait=True)
    yield
    scheduler.stop_scheduler(wait=True)


def test_job_run_is_idempotent_and_records_completion(
    session_factory,
) -> None:
    now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
    calls: list[str] = []

    def operation() -> str:
        calls.append("called")
        return "processed=1"

    first = scheduler._execute_once(
        session_factory,
        job_name="idempotent_test",
        run_key="2026-06-02",
        now=now,
        operation=operation,
    )
    second = scheduler._execute_once(
        session_factory,
        job_name="idempotent_test",
        run_key="2026-06-02",
        now=now,
        operation=operation,
    )

    with session_factory() as session:
        run = session.scalar(
            select(AutomationJobRun).where(
                AutomationJobRun.job_name == "idempotent_test"
            )
        )
        event = session.scalar(
            select(AuditLog).where(AuditLog.event_type == "automation_job")
        )
    assert first
    assert not second
    assert calls == ["called"]
    assert run.run_status == "completed"
    assert run.result_summary == "processed=1"
    assert event is not None


def test_job_failure_is_persisted_without_crashing_the_scheduler(
    session_factory,
) -> None:
    def fail() -> str:
        raise ValueError("synthetic failure")

    completed = scheduler._execute_once(
        session_factory,
        job_name="failure_test",
        run_key="one",
        now=datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc),
        operation=fail,
    )

    with session_factory() as session:
        run = session.scalar(
            select(AutomationJobRun).where(
                AutomationJobRun.job_name == "failure_test"
            )
        )
        event = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_id == str(run.id),
                AuditLog.event_type == "automation_job",
            )
        )
    assert not completed
    assert run.run_status == "failed"
    assert run.error_category == "ValueError"
    assert run.next_retry_at is not None
    assert event.result == "failure"
    assert event.error_category == "ValueError"


def test_daily_dispatch_runs_only_once_and_persists_summary(
    session_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORDERPILOT_BUSINESS_TIMEZONE", "Asia/Kolkata")
    monkeypatch.setenv("TELEGRAM_ENABLED", "false")
    with session_factory() as session:
        session.add(
            AgentSetting(
                setting_key="automation.enabled",
                setting_value="true",
            )
        )
        session.commit()
    now = datetime(2026, 6, 2, 20, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    first = scheduler.dispatch_due_jobs(session_factory=session_factory, now=now)
    second = scheduler.dispatch_due_jobs(session_factory=session_factory, now=now)

    with session_factory() as session:
        runs = session.scalars(
            select(AutomationJobRun).order_by(AutomationJobRun.job_name)
        ).all()
        summary = session.scalar(select(DailyBusinessSummaryRecord))
    assert first == 2
    assert second == 0
    assert {run.job_name for run in runs} == {
        "daily_reminder_check",
        "daily_business_summary",
    }
    assert summary is not None
    assert summary.delivery_status == "pending"


def test_scheduler_lifecycle_is_singleton_and_persisted(
    session_factory,
    owner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORDERPILOT_BUSINESS_TIMEZONE", "Asia/Kolkata")

    started = scheduler.start_scheduler(session_factory=session_factory)
    second_start = scheduler.start_scheduler(session_factory=session_factory)
    with session_factory() as session:
        persisted = scheduler.get_scheduler_status(session, actor=owner)
        state = session.get(AutomationSchedulerState, "primary")
    stopped = scheduler.stop_scheduler(session_factory=session_factory)

    assert started.running
    assert second_start.running
    assert persisted.running
    assert persisted.heartbeat_at is not None
    assert state.state_status == "running"
    assert not stopped.running
    with session_factory() as session:
        state = session.get(AutomationSchedulerState, "primary")
    assert state.state_status == "stopped"


def test_second_process_cannot_take_a_live_scheduler_lease(
    session_factory,
) -> None:
    now = datetime.now(timezone.utc)
    with session_factory() as session:
        session.add(
            AutomationSchedulerState(
                state_id="primary",
                state_status="running",
                process_id="another-process",
                started_at=now,
                heartbeat_at=now,
                lease_expires_at=now + timedelta(minutes=2),
            )
        )
        session.commit()

    with pytest.raises(RuntimeError, match="already active"):
        scheduler._acquire_scheduler_lease(session_factory)

