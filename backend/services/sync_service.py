"""Owner-authorized, SQLite-backed Google Sheets order synchronization."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from backend.models import (
    AuditLog,
    GoogleSheetsIntegrationState,
    GoogleSheetsSync,
    Order,
)
from backend.services.audit_service import add_audit_event
from backend.services.authorization_service import (
    ActorPrincipal,
    require_owner,
)
from integrations.google_sheets import (
    GoogleSheetsClient,
    GoogleSheetsConfig,
    GoogleSheetsConfigurationError,
    GoogleSheetsError,
    order_payload_hash,
)

logger = logging.getLogger(__name__)

ELIGIBLE_ORDER_STATUSES = (
    "new",
    "confirmed",
    "in_preparation",
    "ready",
    "delivered",
)
_IN_PROGRESS_TIMEOUT = timedelta(minutes=10)


class SyncServiceError(RuntimeError):
    """Raised when local synchronization state cannot be read or persisted."""


@dataclass(frozen=True)
class SyncResult:
    order_number: str
    status: Literal[
        "synced",
        "already_synced",
        "skipped",
        "not_configured",
        "in_progress",
        "failed",
    ]
    success: bool
    message: str
    attempt_count: int
    error_category: str | None = None


@dataclass(frozen=True)
class SyncBatchResult:
    results: tuple[SyncResult, ...]

    @property
    def succeeded(self) -> int:
        return sum(item.success for item in self.results)

    @property
    def failed(self) -> int:
        return sum(item.status == "failed" for item in self.results)

    @property
    def pending(self) -> int:
        return sum(item.status == "not_configured" for item in self.results)


@dataclass(frozen=True)
class ConnectionTestResult:
    success: bool
    status: str
    message: str
    error_category: str | None = None


@dataclass(frozen=True)
class GoogleSheetsSyncSummary:
    connection_status: str
    configured: bool
    pending_count: int
    failed_count: int
    last_success_at: datetime | None
    last_error_category: str | None = None


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _load_configuration() -> GoogleSheetsConfig:
    from integrations.google_sheets import load_google_sheets_config

    return load_google_sheets_config()


def _connection_state(
    session: Session,
    *,
    config_fingerprint: str,
    status: str,
    error_category: str | None = None,
) -> GoogleSheetsIntegrationState:
    state = session.get(GoogleSheetsIntegrationState, 1)
    if state is None:
        state = GoogleSheetsIntegrationState(
            id=1,
            connection_status=status,
            config_fingerprint=config_fingerprint,
        )
        session.add(state)
    state.connection_status = status
    state.config_fingerprint = config_fingerprint
    state.last_checked_at = _now_utc()
    if status == "connected":
        state.last_verified_at = state.last_checked_at
    state.last_error_category = error_category
    return state


def _get_or_create_sync_state(session: Session, order: Order) -> GoogleSheetsSync:
    state = session.scalar(
        select(GoogleSheetsSync).where(GoogleSheetsSync.order_id == order.id)
    )
    if state is not None:
        if state.order_number != order.order_number:
            state.order_number = order.order_number
        return state
    state = GoogleSheetsSync(
        order_id=order.id,
        order_number=order.order_number,
        sync_status="pending",
    )
    session.add(state)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        state = session.scalar(
            select(GoogleSheetsSync).where(GoogleSheetsSync.order_id == order.id)
        )
        if state is None:
            raise SyncServiceError(
                "The local synchronization record could not be created."
            )
    return state


def _save(session: Session, operation: str) -> None:
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        logger.error(
            "Google Sheets synchronization state could not be saved (operation=%s, error=%s)",
            operation,
            type(exc).__name__,
        )
        raise SyncServiceError(
            "Google Sheets synchronization state could not be saved."
        ) from exc


def _audit(
    session: Session,
    *,
    event_type: str,
    order_number: str,
    result: str,
    actor: ActorPrincipal,
    error_category: str | None = None,
) -> None:
    add_audit_event(
        session,
        event_type=event_type,
        entity_type="order",
        entity_id=order_number,
        action="google_sheets_sync",
        result=result,
        actor_id=actor.actor_id,
        actor_role=actor.role.value,
        error_category=error_category,
        details={"error_category": error_category} if error_category else {},
    )


def _get_order(session: Session, order_id: int) -> Order | None:
    return session.scalar(
        select(Order)
        .options(joinedload(Order.product))
        .where(Order.id == order_id)
    )


def _not_configured_result(
    order: Order,
    attempt_count: int,
    error: GoogleSheetsConfigurationError,
) -> SyncResult:
    return SyncResult(
        order_number=order.order_number,
        status="not_configured",
        success=False,
        message=str(error),
        attempt_count=attempt_count,
        error_category=error.category,
    )


def sync_order(
    session: Session,
    order_id: int,
    *,
    actor: ActorPrincipal,
    client: GoogleSheetsClient | None = None,
) -> SyncResult:
    """Idempotently append or update one eligible order in the configured sheet."""
    acting_owner = require_owner(actor)
    if order_id <= 0:
        raise ValueError("A valid order ID is required.")
    try:
        order = _get_order(session, order_id)
    except SQLAlchemyError as exc:
        raise SyncServiceError("The order could not be loaded for synchronization.") from exc
    if order is None:
        raise SyncServiceError("The requested order does not exist.")
    if order.order_status not in ELIGIBLE_ORDER_STATUSES:
        return SyncResult(
            order_number=order.order_number,
            status="skipped",
            success=False,
            message="This order is not eligible for Google Sheets synchronization.",
            attempt_count=0,
        )

    state = _get_or_create_sync_state(session, order)
    try:
        config = _load_configuration()
    except GoogleSheetsConfigurationError as exc:
        _save(session, "save pending state")
        return _not_configured_result(order, state.attempt_count, exc)

    if config.configuration_error is not None:
        _save(session, "save pending state")
        return _not_configured_result(
            order,
            state.attempt_count,
            config.configuration_error,
        )

    current_payload_hash = order_payload_hash(order)
    if (
        state.sync_status == "synced"
        and state.last_synced_payload_hash == current_payload_hash
    ):
        return SyncResult(
            order_number=order.order_number,
            status="already_synced",
            success=True,
            message="This order is already synchronized and has not changed.",
            attempt_count=state.attempt_count,
        )

    now = _now_utc()
    claim = session.execute(
        update(GoogleSheetsSync)
        .where(
            GoogleSheetsSync.id == state.id,
            or_(
                GoogleSheetsSync.sync_status != "syncing",
                GoogleSheetsSync.last_attempt_at.is_(None),
                GoogleSheetsSync.last_attempt_at
                <= now - _IN_PROGRESS_TIMEOUT,
            ),
        )
        .values(
            sync_status="syncing",
            attempt_count=GoogleSheetsSync.attempt_count + 1,
            last_attempt_at=now,
            last_error_category=None,
            last_error_message=None,
            updated_at=now,
        )
    )
    if claim.rowcount != 1:
        session.rollback()
        return SyncResult(
            order_number=order.order_number,
            status="in_progress",
            success=False,
            message="Another synchronization attempt is still in progress.",
            attempt_count=state.attempt_count,
        )
    _save(session, "claim order synchronization")
    session.refresh(state)
    attempt_count = state.attempt_count

    try:
        sheets_client = client or GoogleSheetsClient.from_environment()
        sheets_client.upsert_order(order)
    except GoogleSheetsError as exc:
        return _mark_sync_failure(
            session,
            order=order,
            attempt_count=attempt_count,
            actor=acting_owner,
            category=exc.category,
            message=str(exc),
            config_fingerprint=config.fingerprint,
        )
    except Exception as exc:
        logger.error(
            "Unexpected Google Sheets synchronization failure (error=%s)",
            type(exc).__name__,
        )
        return _mark_sync_failure(
            session,
            order=order,
            attempt_count=attempt_count,
            actor=acting_owner,
            category="unexpected_error",
            message="Google Sheets synchronization failed unexpectedly.",
            config_fingerprint=config.fingerprint,
        )

    state.sync_status = "synced"
    state.last_success_at = _now_utc()
    state.last_synced_order_updated_at = order.updated_at
    state.last_synced_payload_hash = current_payload_hash
    state.last_error_category = None
    state.last_error_message = None
    fingerprint = config.fingerprint
    if fingerprint:
        _connection_state(
            session,
            config_fingerprint=fingerprint,
            status="connected",
        )
    _audit(
        session,
        event_type="google_sheets_sync_succeeded",
        order_number=order.order_number,
        result="success",
        actor=acting_owner,
    )
    _save(session, "record confirmed synchronization")
    return SyncResult(
        order_number=order.order_number,
        status="synced",
        success=True,
        message="Google Sheets confirmed the order synchronization.",
        attempt_count=attempt_count,
    )


def _mark_sync_failure(
    session: Session,
    *,
    order: Order,
    attempt_count: int,
    actor: ActorPrincipal,
    category: str,
    message: str,
    config_fingerprint: str | None,
) -> SyncResult:
    state = session.scalar(
        select(GoogleSheetsSync).where(GoogleSheetsSync.order_id == order.id)
    )
    if state is None:
        raise SyncServiceError("The local synchronization record is missing.")
    state.sync_status = "failed"
    state.last_error_category = category[:64]
    state.last_error_message = message[:500]
    if config_fingerprint:
        _connection_state(
            session,
            config_fingerprint=config_fingerprint,
            status="failed",
            error_category=category,
        )
    _audit(
        session,
        event_type="google_sheets_sync_failed",
        order_number=order.order_number,
        result="failure",
        actor=actor,
        error_category=category,
    )
    _save(session, "record failed synchronization")
    return SyncResult(
        order_number=order.order_number,
        status="failed",
        success=False,
        message=message,
        attempt_count=attempt_count,
        error_category=category,
    )


def get_eligible_orders(
    session: Session,
    *,
    actor: ActorPrincipal,
) -> list[Order]:
    """List orders eligible for outbound synchronization; owner access required."""
    require_owner(actor)
    try:
        return list(
            session.scalars(
                select(Order)
                .options(joinedload(Order.product))
                .where(Order.order_status.in_(ELIGIBLE_ORDER_STATUSES))
                .order_by(Order.created_at.desc(), Order.id.desc())
            ).unique().all()
        )
    except SQLAlchemyError as exc:
        raise SyncServiceError("Eligible orders could not be loaded.") from exc


def sync_all_eligible_orders(
    session: Session,
    *,
    actor: ActorPrincipal,
) -> SyncBatchResult:
    """Attempt all currently eligible orders and return individual results."""
    eligible_orders = get_eligible_orders(session, actor=actor)
    results = tuple(
        sync_order(session, order.id, actor=actor)
        for order in eligible_orders
    )
    return SyncBatchResult(results=results)


def retry_failed_sync(
    session: Session,
    *,
    actor: ActorPrincipal,
) -> SyncBatchResult:
    """Retry only failed, currently eligible order synchronizations."""
    require_owner(actor)
    try:
        order_ids = list(
            session.scalars(
                select(GoogleSheetsSync.order_id)
                .join(Order, Order.id == GoogleSheetsSync.order_id)
                .where(
                    GoogleSheetsSync.sync_status == "failed",
                    Order.order_status.in_(ELIGIBLE_ORDER_STATUSES),
                )
                .order_by(GoogleSheetsSync.last_attempt_at, GoogleSheetsSync.id)
            ).all()
        )
    except SQLAlchemyError as exc:
        raise SyncServiceError("Failed synchronization records could not be loaded.") from exc
    return SyncBatchResult(
        results=tuple(
            sync_order(session, order_id, actor=actor) for order_id in order_ids
        )
    )


def test_google_sheets_connection(
    session: Session,
    *,
    actor: ActorPrincipal,
    client: GoogleSheetsClient | None = None,
) -> ConnectionTestResult:
    """Verify spreadsheet access with a real metadata request; never assume success."""
    acting_owner = require_owner(actor)
    try:
        config = _load_configuration()
    except GoogleSheetsConfigurationError as exc:
        return ConnectionTestResult(
            False, "not_configured", str(exc), exc.category
        )
    if config.configuration_error is not None:
        return ConnectionTestResult(
            False,
            "not_configured",
            str(config.configuration_error),
            config.configuration_error.category,
        )

    try:
        sheets_client = client or GoogleSheetsClient.from_environment()
        sheets_client.test_connection()
    except GoogleSheetsError as exc:
        fingerprint = config.fingerprint
        if fingerprint:
            _connection_state(
                session,
                config_fingerprint=fingerprint,
                status="failed",
                error_category=exc.category,
            )
            add_audit_event(
                session,
                event_type="google_sheets_connection_test_failed",
                entity_type="integration",
                entity_id="google_sheets",
                action="test_connection",
                result="failure",
                actor_id=acting_owner.actor_id,
                actor_role=acting_owner.role.value,
                error_category=exc.category,
                details={"error_category": exc.category},
            )
            _save(session, "record failed connection test")
        return ConnectionTestResult(
            False, "failed", str(exc), exc.category
        )

    fingerprint = config.fingerprint
    if fingerprint:
        _connection_state(
            session,
            config_fingerprint=fingerprint,
            status="connected",
        )
        add_audit_event(
            session,
            event_type="google_sheets_connection_test_succeeded",
            entity_type="integration",
            entity_id="google_sheets",
            action="test_connection",
            result="success",
            actor_id=acting_owner.actor_id,
            actor_role=acting_owner.role.value,
            details={},
        )
        _save(session, "record successful connection test")
    return ConnectionTestResult(
        True,
        "connected",
        "Google Sheets confirmed access to the configured spreadsheet.",
    )


def get_sync_history(
    session: Session,
    *,
    actor: ActorPrincipal,
    limit: int = 100,
) -> list[AuditLog]:
    """Return sanitized integration audit history to an authenticated owner."""
    require_owner(actor)
    safe_limit = max(1, min(limit, 500))
    try:
        return list(
            session.scalars(
                select(AuditLog)
                .where(
                    AuditLog.event_type.in_(
                        (
                            "google_sheets_sync_succeeded",
                            "google_sheets_sync_failed",
                            "google_sheets_connection_test_succeeded",
                            "google_sheets_connection_test_failed",
                        )
                    )
                )
                .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                .limit(safe_limit)
            ).all()
        )
    except SQLAlchemyError as exc:
        raise SyncServiceError("Synchronization history could not be loaded.") from exc


def get_sync_summary(session: Session) -> GoogleSheetsSyncSummary:
    """Read local sync counts and last confirmed connection without network calls."""
    try:
        config = _load_configuration()
    except GoogleSheetsConfigurationError as exc:
        config = None
        configuration_error = exc
    else:
        configuration_error = config.configuration_error

    try:
        eligible_orders = session.scalars(
            select(Order)
            .options(
                joinedload(Order.product),
                joinedload(Order.google_sheets_sync),
            )
            .where(Order.order_status.in_(ELIGIBLE_ORDER_STATUSES))
        ).unique().all()
        pending_count = 0
        failed_count = 0
        for order in eligible_orders:
            state = order.google_sheets_sync
            if state is None or state.sync_status in {"pending", "syncing"}:
                pending_count += 1
            elif state.sync_status == "failed":
                failed_count += 1
            elif (
                state.sync_status == "synced"
                and state.last_synced_payload_hash != order_payload_hash(order)
            ):
                pending_count += 1
        last_success_at = session.scalar(
            select(func.max(GoogleSheetsSync.last_success_at))
        )
        state = session.get(GoogleSheetsIntegrationState, 1)
    except SQLAlchemyError as exc:
        raise SyncServiceError("Google Sheets status could not be loaded.") from exc

    fingerprint = config.fingerprint if config is not None else None
    if configuration_error is not None:
        if configuration_error.category == "disabled":
            connection_status = "Disabled"
        elif configuration_error.category in {
            "invalid_enabled_value",
            "credential_file_not_found",
        }:
            connection_status = "Invalid configuration"
        else:
            connection_status = "Not configured"
        return GoogleSheetsSyncSummary(
            connection_status=connection_status,
            configured=False,
            pending_count=pending_count,
            failed_count=failed_count,
            last_success_at=last_success_at,
        )
    if state is None or state.config_fingerprint != fingerprint:
        connection_status = "Configured · not verified"
        error_category = None
    else:
        connection_status = (
            "Connected"
            if state.connection_status == "connected"
            else "Connection failed"
            if state.connection_status == "failed"
            else "Configured · not verified"
        )
        error_category = state.last_error_category
    return GoogleSheetsSyncSummary(
        connection_status=connection_status,
        configured=True,
        pending_count=pending_count,
        failed_count=failed_count,
        last_success_at=last_success_at,
        last_error_category=error_category,
    )
