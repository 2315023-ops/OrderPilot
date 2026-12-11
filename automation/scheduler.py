"""Standalone APScheduler runner for OrderPilot reminders and daily summaries."""

import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import sleep
from typing import Callable

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from automation.time_utils import (
    as_business_datetime,
    as_utc_naive,
    business_timezone,
)
from backend.database import SessionLocal, initialize_database
from backend.models import AutomationJobRun
from backend.models import AutomationSchedulerState
from backend.services.authorization_service import ActorPrincipal, require_owner
from backend.services.audit_service import add_audit_event
from backend.services.reminder_service import (
    ReminderRunResult,
    _read_automation_settings,
    run_reminder_check,
)
from backend.services.summary_service import (
    deliver_due_summaries,
    generate_scheduled_summary,
)
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)
_scheduler_lock = threading.RLock()
_scheduler: BackgroundScheduler | None = None


@dataclass(frozen=True)
class SchedulerStatus:
    running: bool
    next_tick_at: datetime | None
    heartbeat_at: datetime | None = None


def _claim_job(
    session_factory,
    *,
    job_name: str,
    run_key: str,
    now: datetime,
) -> tuple[int | None, int]:
    now_value = as_utc_naive(now)
    with session_factory() as session:
        current = session.scalar(
            select(AutomationJobRun).where(
                AutomationJobRun.job_name == job_name,
                AutomationJobRun.run_key == run_key,
            )
        )
        if current is None:
            row = AutomationJobRun(
                job_name=job_name,
                run_key=run_key,
                run_status="running",
                attempt_count=1,
                started_at=now_value,
            )
            session.add(row)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                return None, 0
            return row.id, row.attempt_count
        if current.run_status == "completed" or current.attempt_count >= 3:
            return None, current.attempt_count
        stale_running = (
            current.run_status == "running"
            and current.started_at
            <= now_value - timedelta(minutes=10)
        )
        failed_ready = (
            current.run_status == "failed"
            and (
                current.next_retry_at is None
                or current.next_retry_at <= now_value
            )
        )
        if not (stale_running or failed_ready):
            return None, current.attempt_count
        next_attempt = current.attempt_count + 1
        claimed = session.execute(
            update(AutomationJobRun)
            .where(
                AutomationJobRun.id == current.id,
                AutomationJobRun.run_status == current.run_status,
                AutomationJobRun.attempt_count == current.attempt_count,
            )
            .values(
                run_status="running",
                attempt_count=next_attempt,
                started_at=now_value,
                completed_at=None,
                next_retry_at=None,
                error_category=None,
                result_summary=None,
            )
        )
        session.commit()
        return (current.id, next_attempt) if claimed.rowcount == 1 else (None, 0)


def _finish_job(
    session_factory,
    *,
    run_id: int,
    success: bool,
    now: datetime,
    result_summary: str | None = None,
    error_category: str | None = None,
) -> None:
    with session_factory() as session:
        row = session.get(AutomationJobRun, run_id)
        if row is None:
            raise RuntimeError("The automation run record disappeared.")
        row.run_status = "completed" if success else "failed"
        row.completed_at = as_utc_naive(now)
        row.result_summary = result_summary[:512] if result_summary else None
        row.error_category = error_category[:64] if error_category else None
        row.next_retry_at = (
            as_utc_naive(now + timedelta(minutes=5))
            if not success and row.attempt_count < 3
            else None
        )
        add_audit_event(
            session,
            event_type="automation_job",
            entity_type="automation_job_run",
            entity_id=row.id,
            action=row.job_name,
            result="success" if success else "failure",
            actor_id="automation:scheduler",
            actor_role="agent",
            approval_status="not_required",
            error_category=error_category,
            details={
                "run_key": row.run_key,
                "attempt_count": row.attempt_count,
                "result_summary": row.result_summary or "",
            },
        )
        session.commit()


def _execute_once(
    session_factory,
    *,
    job_name: str,
    run_key: str,
    now: datetime,
    operation: Callable[[], str],
) -> bool:
    run_id, attempt_count = _claim_job(
        session_factory, job_name=job_name, run_key=run_key, now=now
    )
    if run_id is None:
        return False
    logger.info(
        "Automation job started (job=%s, attempt=%s)",
        job_name,
        attempt_count,
    )
    try:
        result_summary = operation()
    except Exception as exc:
        error_category = type(exc).__name__
        logger.error(
            "Automation job failed (job=%s, error=%s)",
            job_name,
            error_category,
        )
        _finish_job(
            session_factory,
            run_id=run_id,
            success=False,
            now=now,
            error_category=error_category,
        )
        return False
    _finish_job(
        session_factory,
        run_id=run_id,
        success=True,
        now=now,
        result_summary=result_summary,
    )
    logger.info("Automation job completed (job=%s)", job_name)
    return True


def _reminder_summary(result: ReminderRunResult) -> str:
    return (
        f"created={result.created}, sent={result.sent}, pending={result.pending}, "
        f"failed={result.failed}, cancelled={result.cancelled}"
    )


def dispatch_due_jobs(
    *,
    session_factory=SessionLocal,
    now: datetime | None = None,
) -> int:
    """Run configured once-daily jobs after their local business-time targets."""
    timezone_value = business_timezone()
    moment = as_business_datetime(now, timezone_value)
    with session_factory() as session:
        settings = _read_automation_settings(session)
    if not settings.enabled:
        return 0

    completed = 0
    local_now = moment.timetz().replace(tzinfo=None)
    run_key = moment.date().isoformat()
    if local_now >= settings.reminder_time:
        def run_reminders() -> str:
            with session_factory() as session:
                result = run_reminder_check(
                    session,
                    actor=None,
                    now=moment,
                )
            return _reminder_summary(result)

        completed += int(
            _execute_once(
                session_factory,
                job_name="daily_reminder_check",
                run_key=run_key,
                now=moment,
                operation=run_reminders,
            )
        )
    if local_now >= settings.summary_time:
        def run_summary() -> str:
            summary = generate_scheduled_summary(
                session_factory=session_factory,
                now=moment,
            )
            deliveries = deliver_due_summaries(
                session_factory=session_factory,
                now=moment,
            )
            confirmed = sum(1 for delivery in deliveries if delivery.delivery_confirmed)
            return (
                f"report_date={summary.report_date.isoformat()}, "
                f"telegram_deliveries_confirmed={confirmed}"
            )

        completed += int(
            _execute_once(
                session_factory,
                job_name="daily_business_summary",
                run_key=run_key,
                now=moment,
                operation=run_summary,
            )
        )
    return completed


def retry_due_deliveries(
    *,
    session_factory=SessionLocal,
    now: datetime | None = None,
) -> tuple[ReminderRunResult | None, int]:
    """Retry only safely retryable, due reminder and owner-summary deliveries."""
    timezone_value = business_timezone()
    moment = as_business_datetime(now, timezone_value)
    with session_factory() as session:
        settings = _read_automation_settings(session)
    if not settings.enabled:
        return None, 0
    with session_factory() as session:
        reminder_result = run_reminder_check(
            session,
            actor=None,
            now=moment,
            create_candidates=False,
        )
    summary_results = deliver_due_summaries(
        session_factory=session_factory,
        now=moment,
    )
    confirmed = sum(1 for result in summary_results if result.delivery_confirmed)
    return reminder_result, confirmed


def _scheduled_dispatch() -> None:
    if not _renew_scheduler_lease():
        return
    try:
        dispatch_due_jobs()
    except Exception as exc:
        logger.error(
            "Automation dispatch failed (error=%s)",
            type(exc).__name__,
        )


def _scheduled_retry() -> None:
    if not _renew_scheduler_lease():
        return
    try:
        timezone_value = business_timezone()
        now = datetime.now(timezone_value)
        slot_minute = (now.minute // 15) * 15
        slot = now.replace(minute=slot_minute, second=0, microsecond=0)

        def operation() -> str:
            result, confirmed_summaries = retry_due_deliveries(now=now)
            return (
                f"reminder_messages_sent={result.sent if result else 0}, "
                f"summary_messages_confirmed={confirmed_summaries}"
            )

        _execute_once(
            SessionLocal,
            job_name="retry_due_deliveries",
            run_key=slot.isoformat(),
            now=now,
            operation=operation,
        )
    except Exception as exc:
        logger.error(
            "Automation retry dispatch failed (error=%s)",
            type(exc).__name__,
        )


def _acquire_scheduler_lease(session_factory=SessionLocal) -> None:
    now = datetime.now(timezone.utc)
    now_value = as_utc_naive(now)
    current_process = str(os.getpid())
    with session_factory() as session:
        row = session.get(AutomationSchedulerState, "primary")
        if (
            row is not None
            and row.state_status == "running"
            and row.process_id != current_process
            and row.lease_expires_at is not None
            and row.lease_expires_at.replace(tzinfo=timezone.utc) > now
        ):
            raise RuntimeError(
                "Another OrderPilot automation scheduler is already active."
            )
        if row is None:
            row = AutomationSchedulerState(
                state_id="primary",
                state_status="running",
                process_id=current_process,
                started_at=now_value,
                heartbeat_at=now_value,
                lease_expires_at=as_utc_naive(now + timedelta(minutes=3)),
            )
            session.add(row)
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise RuntimeError(
                    "Another OrderPilot automation scheduler is already starting."
                ) from exc
            return
        acquired = session.execute(
            update(AutomationSchedulerState)
            .where(
                AutomationSchedulerState.state_id == "primary",
                or_(
                    AutomationSchedulerState.state_status == "stopped",
                    AutomationSchedulerState.lease_expires_at.is_(None),
                    AutomationSchedulerState.lease_expires_at <= now_value,
                    AutomationSchedulerState.process_id == current_process,
                ),
            )
            .values(
                state_status="running",
                process_id=current_process,
                started_at=now_value,
                heartbeat_at=now_value,
                lease_expires_at=as_utc_naive(now + timedelta(minutes=3)),
            )
        )
        session.commit()
        if acquired.rowcount != 1:
            raise RuntimeError(
                "Another OrderPilot automation scheduler is already active."
            )


def _renew_scheduler_lease(session_factory=SessionLocal) -> bool:
    global _scheduler
    now = datetime.now(timezone.utc)
    try:
        with session_factory() as session:
            result = session.execute(
                update(AutomationSchedulerState)
                .where(
                    AutomationSchedulerState.state_id == "primary",
                    AutomationSchedulerState.state_status == "running",
                    AutomationSchedulerState.process_id == str(os.getpid()),
                )
                .values(
                    heartbeat_at=as_utc_naive(now),
                    lease_expires_at=as_utc_naive(now + timedelta(minutes=3)),
                )
            )
            session.commit()
    except SQLAlchemyError as exc:
        logger.error(
            "Automation scheduler lease renewal failed (error=%s)",
            type(exc).__name__,
        )
        return False
    if result.rowcount != 1:
        logger.error("Automation scheduler lease is no longer owned by this process")
        with _scheduler_lock:
            if _scheduler is not None and _scheduler.running:
                _scheduler.shutdown(wait=False)
                _scheduler = None
        return False
    return True


def start_scheduler(*, session_factory=SessionLocal) -> SchedulerStatus:
    """Start one bounded scheduler instance in this process."""
    global _scheduler
    timezone_value = business_timezone()
    with _scheduler_lock:
        if _scheduler is not None and _scheduler.running:
            return SchedulerStatus(
                True,
                _scheduler.get_job("automation_dispatch").next_run_time,
            )
        if session_factory is SessionLocal:
            initialize_database()
        _acquire_scheduler_lease(session_factory)
        scheduler = BackgroundScheduler(timezone=timezone_value, daemon=True)
        scheduler.add_job(
            _scheduled_dispatch,
            trigger=IntervalTrigger(minutes=1, timezone=timezone_value),
            id="automation_dispatch",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )
        scheduler.add_job(
            _scheduled_retry,
            trigger=IntervalTrigger(minutes=15, timezone=timezone_value),
            id="automation_retry",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
        )
        try:
            scheduler.start()
        except Exception:
            with session_factory() as session:
                session.execute(
                    update(AutomationSchedulerState)
                    .where(
                        AutomationSchedulerState.state_id == "primary",
                        AutomationSchedulerState.process_id == str(os.getpid()),
                    )
                    .values(
                        state_status="stopped",
                        lease_expires_at=None,
                    )
                )
                session.commit()
            raise
        _scheduler = scheduler
        logger.info("OrderPilot background scheduler started")
        return SchedulerStatus(
            True,
            scheduler.get_job("automation_dispatch").next_run_time,
        )


def stop_scheduler(
    *, wait: bool = True, session_factory=SessionLocal
) -> SchedulerStatus:
    """Stop the in-process scheduler and wait for current jobs by default."""
    global _scheduler
    with _scheduler_lock:
        if _scheduler is None or not _scheduler.running:
            _scheduler = None
            return SchedulerStatus(False, None)
        _scheduler.shutdown(wait=wait)
        _scheduler = None
        with session_factory() as session:
            session.execute(
                update(AutomationSchedulerState)
                .where(
                    AutomationSchedulerState.state_id == "primary",
                    AutomationSchedulerState.process_id == str(os.getpid()),
                )
                .values(
                    state_status="stopped",
                    heartbeat_at=as_utc_naive(datetime.now(timezone.utc)),
                    lease_expires_at=None,
                )
            )
            session.commit()
        logger.info("OrderPilot background scheduler stopped")
        return SchedulerStatus(False, None)


def get_scheduler_status(
    session: Session | None = None,
    *,
    actor: ActorPrincipal | None = None,
) -> SchedulerStatus:
    if session is not None:
        require_owner(actor)
        row = session.get(AutomationSchedulerState, "primary")
        if row is None or row.lease_expires_at is None:
            return SchedulerStatus(False, None)
        now = datetime.now(timezone.utc)
        lease = row.lease_expires_at.replace(tzinfo=timezone.utc)
        heartbeat = (
            row.heartbeat_at.replace(tzinfo=timezone.utc)
            if row.heartbeat_at is not None
            else None
        )
        return SchedulerStatus(
            row.state_status == "running" and lease > now,
            None,
            heartbeat,
        )
    with _scheduler_lock:
        if _scheduler is None or not _scheduler.running:
            return SchedulerStatus(False, None)
        job = _scheduler.get_job("automation_dispatch")
        return SchedulerStatus(True, job.next_run_time if job else None)


def main() -> None:
    """Run the standalone scheduler until Ctrl+C, then shut it down cleanly."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    start_scheduler()
    try:
        while True:
            sleep(1)
    except KeyboardInterrupt:
        logger.info("Shutdown requested")
    finally:
        stop_scheduler()


if __name__ == "__main__":
    main()
