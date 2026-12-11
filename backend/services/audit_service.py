"""Persistent, append-only audit events with sensitive-value redaction."""

import json
import logging
from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agent.safety import sanitize_audit_details
from backend.models import AuditLog

logger = logging.getLogger(__name__)


class AuditServiceError(RuntimeError):
    """Raised when an audit event cannot be persisted."""


def add_audit_event(
    session: Session,
    *,
    event_type: str,
    entity_type: str,
    entity_id: str | int,
    action: str,
    result: str,
    actor_id: str | None = None,
    actor_role: str | None = None,
    approval_status: str | None = None,
    approver_id: str | None = None,
    error_category: str | None = None,
    details: Mapping[str, object] | None = None,
) -> AuditLog:
    """Add a sanitized audit row to the caller's current transaction."""
    safe_details = sanitize_audit_details(dict(details or {}))
    audit_event = AuditLog(
        event_type=event_type[:64],
        entity_type=entity_type[:64],
        entity_id=str(entity_id)[:64],
        action=action[:64],
        result=result[:32],
        actor_id=actor_id[:128] if actor_id else None,
        actor_role=actor_role[:16] if actor_role else None,
        approval_status=approval_status[:16] if approval_status else None,
        approver_id=approver_id[:128] if approver_id else None,
        error_category=error_category[:64] if error_category else None,
        details=json.dumps(safe_details, ensure_ascii=True, sort_keys=True),
    )
    session.add(audit_event)
    return audit_event


def record_audit_event(
    session: Session,
    **event: object,
) -> AuditLog:
    """Persist one audit event, rolling back and reporting only a safe category."""
    audit_event = add_audit_event(session, **event)  # type: ignore[arg-type]
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        logger.error(
            "Audit event persistence failed (event_type=%s, error=%s)",
            audit_event.event_type,
            type(exc).__name__,
        )
        raise AuditServiceError(
            "Unable to persist the audit event."
        ) from exc
    return audit_event


def list_audit_events(
    session: Session,
    *,
    actor: object,
    limit: int = 100,
) -> list[AuditLog]:
    """Return audit history only to an authenticated owner."""
    from backend.services.authorization_service import (
        ActorPrincipal,
        require_owner,
    )

    if not isinstance(actor, ActorPrincipal):
        raise PermissionError("Only an authenticated owner may read audit history.")
    require_owner(actor)
    bounded_limit = max(1, min(limit, 500))
    try:
        return list(
            session.scalars(
                select(AuditLog)
                .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                .limit(bounded_limit)
            ).all()
        )
    except SQLAlchemyError as exc:
        logger.error("Audit history retrieval failed (error=%s)", type(exc).__name__)
        raise AuditServiceError("Unable to retrieve audit history.") from exc
