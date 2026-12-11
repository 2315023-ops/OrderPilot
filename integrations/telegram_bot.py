"""Optional Telegram Bot API integration with persisted deduplication."""

import logging
import os
import re
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import requests
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from backend.config import load_project_environment
load_project_environment()

from agent.orchestrator import orchestrate_message
from agent.schemas import AgentContext, WorkflowResult
from backend.database import SessionLocal
from backend.models import (
    Conversation,
    Customer,
    Message,
    TelegramIdentityLink,
    TelegramInboundMessage,
    TelegramPollingState,
)
from backend.services.audit_service import add_audit_event
from backend.services.authorization_service import (
    ActorPrincipal,
    require_owner,
)
from backend.services.authorization_service import customer_principal
from backend.services.customer_service import get_customer_by_id

logger = logging.getLogger(__name__)

MAX_TELEGRAM_TEXT_LENGTH = 4096
TELEGRAM_POLLING_STATE_KEY = "telegram"


class TelegramConfigurationError(ValueError):
    """Raised when Telegram configuration is missing or malformed."""


class TelegramAPIError(RuntimeError):
    """Raised when Telegram does not confirm an API request."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        retry_after_seconds: int | None = None,
    ) -> None:
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message)


class TelegramIdentityError(ValueError):
    """Raised when a Telegram identity link cannot safely be changed."""


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str | None = field(repr=False)
    owner_chat_id: str | None
    enabled: bool

    @property
    def configured(self) -> bool:
        return bool(self.bot_token and self.owner_chat_id)


@dataclass(frozen=True)
class IncomingTelegramMessage:
    update_id: int
    chat_id: str
    telegram_user_id: str
    message_id: str
    text: str
    is_private: bool


@dataclass(frozen=True)
class TelegramProcessingResult:
    status: str
    delivery_status: str
    workflow: WorkflowResult | None = None
    error_category: str | None = None


def load_telegram_config(
    environ: Mapping[str, str] | None = None,
    *,
    require_enabled: bool = True,
) -> TelegramConfig:
    """Load Telegram settings without returning secrets in validation errors."""
    values = environ if environ is not None else os.environ
    enabled_value = values.get("TELEGRAM_ENABLED", "false").strip().casefold()
    if enabled_value not in {"true", "false"}:
        raise TelegramConfigurationError(
            "TELEGRAM_ENABLED must be either true or false."
        )
    enabled = enabled_value == "true"
    token = values.get("TELEGRAM_BOT_TOKEN", "").strip() or None
    owner_chat_id = values.get("TELEGRAM_OWNER_CHAT_ID", "").strip() or None

    if token and not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token):
        raise TelegramConfigurationError("TELEGRAM_BOT_TOKEN has an invalid format.")
    if owner_chat_id and (
        not owner_chat_id.isdecimal() or int(owner_chat_id) <= 0
    ):
        raise TelegramConfigurationError(
            "TELEGRAM_OWNER_CHAT_ID must be a positive private chat ID."
        )
    if enabled and require_enabled and (token is None or owner_chat_id is None):
        raise TelegramConfigurationError(
            "Telegram is enabled but its bot token or owner chat ID is missing."
        )
    return TelegramConfig(
        bot_token=token,
        owner_chat_id=owner_chat_id,
        enabled=enabled,
    )


def parse_telegram_update(
    update: Mapping[str, object],
) -> IncomingTelegramMessage | None:
    """Parse text messages; non-text updates are safely ignored."""
    message = update.get("message")
    if not isinstance(message, Mapping):
        return None
    chat = message.get("chat")
    sender = message.get("from")
    text = message.get("text")
    message_id = message.get("message_id")
    update_id = update.get("update_id")
    if (
        not isinstance(chat, Mapping)
        or not isinstance(sender, Mapping)
        or not isinstance(text, str)
        or not text.strip()
        or not isinstance(message_id, int)
        or isinstance(message_id, bool)
        or not isinstance(update_id, int)
        or isinstance(update_id, bool)
    ):
        return None
    chat_id = chat.get("id")
    telegram_user_id = sender.get("id")
    chat_type = chat.get("type")
    if (
        not isinstance(chat_id, int)
        or isinstance(chat_id, bool)
        or not isinstance(telegram_user_id, int)
        or isinstance(telegram_user_id, bool)
        or telegram_user_id <= 0
        or message_id <= 0
        or update_id < 0
        or not isinstance(chat_type, str)
    ):
        return None
    sanitized_text = "".join(
        character
        for character in text
        if character in "\t\n\r"
        or unicodedata.category(character) not in {"Cc", "Cs"}
    ).strip()
    if not sanitized_text:
        return None
    return IncomingTelegramMessage(
        update_id=update_id,
        chat_id=str(chat_id),
        telegram_user_id=str(telegram_user_id),
        message_id=str(message_id),
        text=sanitized_text,
        is_private=chat_type == "private",
    )


class TelegramAPIClient:
    """Small HTTP client that never surfaces token-bearing URLs to callers."""

    def __init__(
        self,
        bot_token: str,
        *,
        timeout_seconds: float = 15,
        http_session: requests.Session | None = None,
    ) -> None:
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", bot_token):
            raise TelegramConfigurationError("Telegram bot token is invalid.")
        if timeout_seconds <= 0 or timeout_seconds > 60:
            raise TelegramConfigurationError("Telegram timeout is out of range.")
        self._bot_token = bot_token
        self._timeout_seconds = timeout_seconds
        self._http_session = http_session or requests.Session()

    def call(self, method: str, payload: Mapping[str, object] | None = None) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,40}", method):
            raise TelegramAPIError("Telegram API method is invalid.")
        url = f"https://api.telegram.org/bot{self._bot_token}/{method}"
        try:
            response = self._http_session.post(
                url,
                json=dict(payload or {}),
                timeout=self._timeout_seconds,
            )
            response.raise_for_status()
            body = response.json()
        except requests.ConnectTimeout:
            logger.warning(
                "Telegram API connection timed out (method=%s)",
                method,
            )
            raise TelegramAPIError(
                "Telegram API connection timed out.",
                retryable=True,
            ) from None
        except requests.RequestException as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            retry_after = None
            if status_code == 429:
                try:
                    error_body = response.json()
                    parameters = error_body.get("parameters", {})
                    value = (
                        parameters.get("retry_after")
                        if isinstance(parameters, dict)
                        else None
                    )
                    if isinstance(value, int) and not isinstance(value, bool):
                        retry_after = max(1, min(value, 86400))
                except (ValueError, AttributeError):
                    retry_after = None
            logger.warning(
                "Telegram API request failed (method=%s, error=%s, status=%s)",
                method,
                type(exc).__name__,
                status_code if isinstance(status_code, int) else "unknown",
            )
            raise TelegramAPIError(
                f"Telegram API request failed ({type(exc).__name__}).",
                retryable=status_code == 429,
                retry_after_seconds=retry_after,
            ) from None
        except ValueError:
            raise TelegramAPIError("Telegram returned an invalid response.") from None
        if not isinstance(body, dict) or body.get("ok") is not True:
            error_code = body.get("error_code") if isinstance(body, dict) else None
            safe_code = error_code if isinstance(error_code, int) else "unknown"
            parameters = body.get("parameters") if isinstance(body, dict) else None
            retry_after_value = (
                parameters.get("retry_after")
                if isinstance(parameters, dict)
                else None
            )
            retry_after = (
                max(1, min(retry_after_value, 86400))
                if isinstance(retry_after_value, int)
                and not isinstance(retry_after_value, bool)
                else None
            )
            raise TelegramAPIError(
                f"Telegram API {method} was not accepted (code={safe_code}).",
                retryable=error_code == 429,
                retry_after_seconds=retry_after,
            )
        return body

    def get_me(self) -> dict[str, Any]:
        result = self.call("getMe").get("result")
        if not isinstance(result, dict) or not isinstance(result.get("id"), int):
            raise TelegramAPIError("Telegram did not return bot identity details.")
        return result

    def get_updates(self, *, offset: int | None, timeout: int = 5) -> list[dict[str, Any]]:
        payload: dict[str, object] = {
            "timeout": timeout,
            "allowed_updates": ["message"],
        }
        if offset is not None:
            payload["offset"] = offset
        body = self.call("getUpdates", payload)
        result = body.get("result")
        if not isinstance(result, list) or not all(
            isinstance(update, dict) for update in result
        ):
            raise TelegramAPIError("Telegram returned an invalid updates list.")
        return result

    def send_message(self, chat_id: str, text: str) -> int:
        if not chat_id.isdecimal() or int(chat_id) <= 0:
            raise TelegramAPIError("Telegram recipient chat ID is invalid.")
        body = self.call(
            "sendMessage",
            {"chat_id": chat_id, "text": text[:MAX_TELEGRAM_TEXT_LENGTH]},
        )
        result = body.get("result")
        message_id = result.get("message_id") if isinstance(result, dict) else None
        result_chat = result.get("chat") if isinstance(result, dict) else None
        result_chat_id = (
            result_chat.get("id") if isinstance(result_chat, dict) else None
        )
        if (
            not isinstance(message_id, int)
            or message_id <= 0
            or result_chat_id != int(chat_id)
        ):
            raise TelegramAPIError(
                "Telegram did not confirm delivery of the outgoing message."
            )
        return message_id


def test_telegram_connection(config: TelegramConfig) -> str:
    """Call getMe and return the bot username only after Telegram confirms it."""
    if not config.bot_token:
        raise TelegramConfigurationError("Telegram bot token is not configured.")
    bot = TelegramAPIClient(config.bot_token)
    result = bot.get_me()
    username = result.get("username")
    return f"Telegram confirmed the bot connection (@{username})." if username else (
        "Telegram confirmed the bot connection."
    )


def _insert_message_claim(
    session: Session,
    incoming: IncomingTelegramMessage,
) -> tuple[TelegramInboundMessage, bool]:
    record = TelegramInboundMessage(
        telegram_user_id=incoming.telegram_user_id,
        chat_id=incoming.chat_id,
        message_id=incoming.message_id,
        message_text=incoming.text,
        processing_status="processing",
        delivery_status="not_sent",
    )
    session.add(record)
    try:
        session.commit()
        return record, True
    except IntegrityError:
        session.rollback()
        existing = session.scalar(
            select(TelegramInboundMessage).where(
                TelegramInboundMessage.chat_id == incoming.chat_id,
                TelegramInboundMessage.message_id == incoming.message_id,
            )
        )
        if existing is None:
            raise
        return existing, False


def _ensure_link_request(
    session: Session, incoming: IncomingTelegramMessage
) -> TelegramIdentityLink:
    link = session.scalar(
        select(TelegramIdentityLink).where(
            TelegramIdentityLink.telegram_user_id == incoming.telegram_user_id
        )
    )
    if link is None:
        link = TelegramIdentityLink(
            telegram_user_id=incoming.telegram_user_id,
            chat_id=incoming.chat_id,
            link_status="pending",
        )
        session.add(link)
        add_audit_event(
            session,
            event_type="telegram_identity_link_requested",
            entity_type="telegram_user",
            entity_id=incoming.telegram_user_id,
            action="request_identity_link",
            result="pending",
            actor_id=f"telegram:{incoming.telegram_user_id}",
            actor_role="customer",
        )
    elif link.link_status != "linked":
        link.chat_id = incoming.chat_id
        link.link_status = "pending"
        link.customer_id = None
        link.verified_by = None
        link.verified_at = None
    session.commit()
    return link


def list_pending_telegram_links(
    session: Session, *, actor: ActorPrincipal
) -> list[TelegramIdentityLink]:
    require_owner(actor)
    try:
        return list(
            session.scalars(
                select(TelegramIdentityLink)
                .where(TelegramIdentityLink.link_status == "pending")
                .order_by(TelegramIdentityLink.created_at, TelegramIdentityLink.id)
            ).all()
        )
    except SQLAlchemyError as exc:
        raise TelegramIdentityError(
            "Unable to retrieve pending Telegram identity requests."
        ) from exc


def link_telegram_identity(
    session: Session,
    *,
    telegram_user_id: str,
    customer_id: int,
    actor: ActorPrincipal,
    identity_verified_out_of_band: bool,
) -> TelegramIdentityLink:
    """Link only after the owner confirms independent identity verification."""
    require_owner(actor)
    if not identity_verified_out_of_band:
        raise TelegramIdentityError(
            "Verify the person's identity outside Telegram before linking."
        )
    if not telegram_user_id.isdecimal() or customer_id <= 0:
        raise TelegramIdentityError("Telegram identity or customer ID is invalid.")
    customer = get_customer_by_id(session, customer_id, actor=actor)
    if customer is None:
        raise TelegramIdentityError("The selected customer profile does not exist.")
    link = session.scalar(
        select(TelegramIdentityLink).where(
            TelegramIdentityLink.telegram_user_id == telegram_user_id
        )
    )
    if link is None or link.link_status != "pending":
        raise TelegramIdentityError(
            "A pending Telegram identity request is required before linking."
        )
    link.customer_id = customer.id
    link.link_status = "linked"
    link.verified_by = actor.actor_id
    link.verified_at = datetime.now(timezone.utc)
    add_audit_event(
        session,
        event_type="telegram_identity_linked",
        entity_type="telegram_user",
        entity_id=telegram_user_id,
        action="link_verified_customer",
        result="success",
        actor_id=actor.actor_id,
        actor_role=actor.role.value,
        details={"customer_id": customer.id},
    )
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        raise TelegramIdentityError(
            "Unable to save the verified Telegram identity link."
        ) from exc
    return link


def reject_telegram_identity_link(
    session: Session,
    *,
    telegram_user_id: str,
    actor: ActorPrincipal,
    reason: str | None = None,
) -> None:
    require_owner(actor)
    link = session.scalar(
        select(TelegramIdentityLink).where(
            TelegramIdentityLink.telegram_user_id == telegram_user_id,
            TelegramIdentityLink.link_status == "pending",
        )
    )
    if link is None:
        raise TelegramIdentityError("Pending Telegram identity request not found.")
    link.link_status = "rejected"
    link.customer_id = None
    link.verified_by = actor.actor_id
    link.verified_at = datetime.now(timezone.utc)
    add_audit_event(
        session,
        event_type="telegram_identity_link_rejected",
        entity_type="telegram_user",
        entity_id=telegram_user_id,
        action="reject_identity_link",
        result="rejected",
        actor_id=actor.actor_id,
        actor_role=actor.role.value,
        details={"reason": reason or "No reason provided."},
    )
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        raise TelegramIdentityError(
            "Unable to save the Telegram identity decision."
        ) from exc


def _verified_customer(
    session: Session, incoming: IncomingTelegramMessage
) -> Customer | None:
    link = session.scalar(
        select(TelegramIdentityLink).where(
            TelegramIdentityLink.telegram_user_id == incoming.telegram_user_id,
            TelegramIdentityLink.chat_id == incoming.chat_id,
            TelegramIdentityLink.link_status == "linked",
        )
    )
    if link is None or link.customer_id is None:
        return None
    return get_customer_by_id(
        session,
        link.customer_id,
        actor=customer_principal(link.customer_id),
    )


def _get_or_create_conversation(
    session: Session, customer_id: int
) -> Conversation:
    conversation = session.scalar(
        select(Conversation)
        .where(
            Conversation.customer_id == customer_id,
            Conversation.channel == "telegram",
            Conversation.status == "open",
        )
        .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
        .limit(1)
    )
    if conversation is None:
        conversation = Conversation(
            customer_id=customer_id,
            channel="telegram",
            status="open",
        )
        session.add(conversation)
        session.flush()
    return conversation


def _normalized_command(text: str) -> str | None:
    first = text.split(maxsplit=1)[0] if text else ""
    if not first.startswith("/"):
        return None
    return first.split("@", maxsplit=1)[0].casefold()


def _owner_notification_text(
    workflow: WorkflowResult,
) -> str | None:
    notify = bool(
        workflow.approval_required
        or workflow.intent in {"cancellation", "complaint", "payment_enquiry"}
        or workflow.safety_flagged
        or workflow.execution_status == "failed"
    )
    if not notify:
        return None
    lines = ["OrderPilot Telegram review required."]
    if workflow.approval_id is not None:
        lines.append(f"Approval request: #{workflow.approval_id}.")
    lines.append(f"Intent: {workflow.intent}. Status: {workflow.execution_status}.")
    if workflow.safety_flagged:
        lines.append("Safety review flag raised; customer text is not included.")
    return " ".join(lines)


def _send_and_record(
    session: Session,
    record: TelegramInboundMessage,
    *,
    chat_id: str,
    text: str,
    client: TelegramAPIClient,
    owner_notification: bool = False,
) -> bool:
    if owner_notification:
        try:
            client.send_message(chat_id, text)
        except TelegramAPIError as exc:
            record.owner_notification_status = "failed"
            record.error_category = type(exc).__name__
            session.commit()
            return False
        record.owner_notification_status = "sent"
        session.commit()
        return True

    record.reply_text = text[:MAX_TELEGRAM_TEXT_LENGTH]
    record.delivery_status = "sending"
    session.commit()
    try:
        client.send_message(chat_id, record.reply_text)
    except TelegramAPIError as exc:
        record.delivery_status = "failed"
        record.error_category = type(exc).__name__
        session.commit()
        return False
    record.delivery_status = "sent"
    if record.conversation_id is not None:
        session.add(
            Message(
                conversation_id=record.conversation_id,
                external_message_id=f"reply:{record.message_id}",
                sender="agent",
                message_text=record.reply_text or text,
            )
        )
    session.commit()
    return True


def _record_processing_failure(
    session: Session,
    *,
    incoming: IncomingTelegramMessage,
    config: TelegramConfig,
    client: TelegramAPIClient,
    error: Exception,
) -> None:
    record = session.scalar(
        select(TelegramInboundMessage).where(
            TelegramInboundMessage.chat_id == incoming.chat_id,
            TelegramInboundMessage.message_id == incoming.message_id,
        )
    )
    if record is None:
        return
    record.processing_status = "failed"
    record.error_category = type(error).__name__
    record.reply_text = (
        "I couldn't safely process that request. The owner may need to review it."
    )
    record.delivery_status = "failed"
    if not config.owner_chat_id:
        record.owner_notification_status = "not_configured"
    else:
        record.owner_notification_status = "sending"
    try:
        session.commit()
        if config.owner_chat_id:
            _send_and_record(
                session,
                record,
                chat_id=config.owner_chat_id,
                text=(
                    "OrderPilot Telegram processing error. "
                    "Review the Telegram Integration page; customer content is omitted."
                ),
                client=client,
                owner_notification=True,
            )
    except SQLAlchemyError as persistence_error:
        session.rollback()
        logger.error(
            "Could not persist Telegram failure state (error=%s)",
            type(persistence_error).__name__,
        )


def process_telegram_update(
    update: Mapping[str, object],
    *,
    config: TelegramConfig | None = None,
    session_factory: Callable[[], Session] = SessionLocal,
    api_client: TelegramAPIClient | None = None,
) -> TelegramProcessingResult:
    """Process one private text update at most once and keep delivery explicit."""
    settings = config or load_telegram_config()
    if not settings.enabled or not settings.bot_token:
        raise TelegramConfigurationError(
            "Telegram processing is disabled or not configured."
        )
    incoming = parse_telegram_update(update)
    if incoming is None:
        return TelegramProcessingResult("unsupported", "not_sent")
    if not incoming.is_private:
        return TelegramProcessingResult("ignored_group", "not_sent")
    if len(incoming.text) > MAX_TELEGRAM_TEXT_LENGTH:
        return TelegramProcessingResult(
            "invalid_message",
            "not_sent",
            error_category="too_long",
        )

    client = api_client or TelegramAPIClient(settings.bot_token)
    with session_factory() as session:
        try:
            record, is_new = _insert_message_claim(session, incoming)
        except SQLAlchemyError as exc:
            logger.error(
                "Could not claim Telegram message (error=%s)", type(exc).__name__
            )
            return TelegramProcessingResult(
                "failed", "not_sent", error_category=type(exc).__name__
            )
        if not is_new:
            return TelegramProcessingResult(
                "duplicate",
                record.delivery_status,
                error_category=record.error_category,
            )

        try:
            customer = _verified_customer(session, incoming)
            conversation = None
            if customer is not None:
                conversation = _get_or_create_conversation(session, customer.id)
                record.conversation_id = conversation.id
                session.add(
                    Message(
                        conversation_id=conversation.id,
                        external_message_id=incoming.message_id,
                        sender="customer",
                        message_text=incoming.text,
                    )
                )
                session.commit()
            else:
                _ensure_link_request(session, incoming)

            command = _normalized_command(incoming.text)
            if command == "/help":
                workflow = None
                reply = (
                    "You can ask about listed product prices, place an order, check "
                    "your order status, report a payment, or request a cancellation. "
                    "Private order details require an owner-verified linked account."
                )
            elif command in {"/start", "/link"} and customer is None:
                workflow = None
                reply = (
                    "Welcome to OrderPilot. Your Telegram account is not linked to a "
                    "business customer profile. The owner must verify your identity "
                    "before private order details or account-specific actions are available."
                )
            elif command == "/start":
                workflow = None
                reply = (
                    "Welcome to OrderPilot. Use /help for supported requests. "
                    "Private order information is shown only for your verified profile."
                )
            else:
                if command == "/status":
                    message_text = "Where is my order?"
                elif command == "/cancel":
                    message_text = "Please cancel my order."
                else:
                    message_text = incoming.text
                conversation = (
                    _get_or_create_conversation(session, customer.id)
                    if customer is not None
                    else None
                )
                workflow = orchestrate_message(
                    session,
                    message_text,
                    context=AgentContext(
                        channel="telegram",
                        verified_customer_id=customer.id if customer else None,
                        conversation_id=conversation.id if conversation else None,
                        request_id=f"telegram:{incoming.chat_id}:{incoming.message_id}",
                    ),
                )
                reply = workflow.customer_response or (
                    "I couldn't safely process that request. Please contact the owner."
                )
                record.workflow_intent = workflow.intent
                record.workflow_status = workflow.execution_status
                record.approval_id = workflow.approval_id

            record.processing_status = "processed"
            record.reply_text = reply[:MAX_TELEGRAM_TEXT_LENGTH]
            record.delivery_status = "queued"
            session.commit()

            owner_text = _owner_notification_text(workflow) if workflow else None
            if owner_text is not None:
                if settings.owner_chat_id:
                    record.owner_notification_status = "sending"
                    session.commit()
                    _send_and_record(
                        session,
                        record,
                        chat_id=settings.owner_chat_id,
                        text=owner_text,
                        client=client,
                        owner_notification=True,
                    )
                else:
                    record.owner_notification_status = "not_configured"
                    session.commit()
            else:
                record.owner_notification_status = "not_required"
                session.commit()

            delivered = _send_and_record(
                session,
                record,
                chat_id=incoming.chat_id,
                text=reply,
                client=client,
            )
            if not delivered and settings.owner_chat_id:
                record.owner_notification_status = "sending"
                session.commit()
                _send_and_record(
                    session,
                    record,
                    chat_id=settings.owner_chat_id,
                    text=(
                        "OrderPilot could not confirm delivery of a Telegram reply. "
                        "Automatic resend is disabled to avoid duplicate messages."
                    ),
                    client=client,
                    owner_notification=True,
                )
            return TelegramProcessingResult(
                status="processed",
                delivery_status="sent" if delivered else "failed",
                workflow=workflow,
                error_category=None if delivered else record.error_category,
            )
        except (SQLAlchemyError, ValueError, RuntimeError) as exc:
            session.rollback()
            logger.error(
                "Telegram message processing failed (error=%s)",
                type(exc).__name__,
            )
            _record_processing_failure(
                session,
                incoming=incoming,
                config=settings,
                client=client,
                error=exc,
            )
            return TelegramProcessingResult(
                "failed",
                "failed",
                error_category=type(exc).__name__,
            )
        except Exception as exc:
            session.rollback()
            logger.error(
                "Unexpected Telegram processing error (error=%s)",
                type(exc).__name__,
            )
            _record_processing_failure(
                session,
                incoming=incoming,
                config=settings,
                client=client,
                error=exc,
            )
            return TelegramProcessingResult(
                "failed",
                "not_sent",
                error_category=type(exc).__name__,
            )


def simulate_telegram_message(
    session: Session, message: str
) -> dict[str, object]:
    """Preview a Telegram-like message locally without connecting or sending."""
    workflow = orchestrate_message(
        session,
        message,
        context=AgentContext(channel="telegram"),
        demo_mode=True,
    )
    return {
        "mode": "Simulated Telegram (Demo Mode)",
        "simulated": True,
        "delivery_status": "not_sent_simulation_only",
        "workflow": workflow.model_dump(mode="json"),
    }


def _load_update_offset(session_factory: Callable[[], Session]) -> int | None:
    with session_factory() as session:
        state = session.get(TelegramPollingState, TELEGRAM_POLLING_STATE_KEY)
        return state.last_update_id + 1 if state is not None else None


def _save_update_offset(
    session_factory: Callable[[], Session], update_id: int
) -> None:
    with session_factory() as session:
        state = session.get(TelegramPollingState, TELEGRAM_POLLING_STATE_KEY)
        if state is None:
            state = TelegramPollingState(
                state_key=TELEGRAM_POLLING_STATE_KEY,
                last_update_id=update_id,
            )
            session.add(state)
        elif update_id > state.last_update_id:
            state.last_update_id = update_id
        session.commit()


class TelegramPollingRunner:
    """Managed background poller with bounded requests and a stop signal."""

    def __init__(
        self,
        config: TelegramConfig,
        session_factory: Callable[[], Session] = SessionLocal,
    ) -> None:
        if not config.enabled or not config.bot_token or not config.owner_chat_id:
            raise TelegramConfigurationError(
                "Enable Telegram and configure the bot token and owner chat ID first."
            )
        self._config = config
        self._session_factory = session_factory
        self._stop_event = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name="orderpilot-telegram-poller",
            daemon=True,
        )
        self.last_error: str | None = None

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    @property
    def stopping(self) -> bool:
        return self._stop_event.is_set() and self.alive

    def start(self) -> None:
        if self.alive:
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _run(self) -> None:
        client = TelegramAPIClient(self._config.bot_token or "")
        while not self._stop_event.is_set():
            try:
                offset = _load_update_offset(self._session_factory)
                updates = client.get_updates(offset=offset, timeout=5)
                for update in updates:
                    if self._stop_event.is_set():
                        break
                    update_id = update.get("update_id")
                    if isinstance(update_id, int) and not isinstance(update_id, bool):
                        process_telegram_update(
                            update,
                            config=self._config,
                            session_factory=self._session_factory,
                            api_client=client,
                        )
                        _save_update_offset(self._session_factory, update_id)
                self.last_error = None
            except (TelegramAPIError, SQLAlchemyError) as exc:
                self.last_error = type(exc).__name__
                logger.warning(
                    "Telegram polling iteration failed (error=%s)",
                    type(exc).__name__,
                )
                self._stop_event.wait(1)
            except Exception as exc:
                self.last_error = type(exc).__name__
                logger.error(
                    "Unexpected Telegram polling failure (error=%s)",
                    type(exc).__name__,
                )
                self._stop_event.wait(1)


_RUNNER_LOCK = threading.Lock()
_ACTIVE_RUNNER: TelegramPollingRunner | None = None


def start_telegram_polling(
    config: TelegramConfig | None = None,
    *,
    actor: ActorPrincipal,
    session_factory: Callable[[], Session] = SessionLocal,
) -> str:
    """Start one controlled background poller without blocking Streamlit."""
    global _ACTIVE_RUNNER
    require_owner(actor)
    settings = config or load_telegram_config()
    with _RUNNER_LOCK:
        if _ACTIVE_RUNNER is not None and _ACTIVE_RUNNER.alive:
            return "Telegram polling is already running."
        _ACTIVE_RUNNER = TelegramPollingRunner(settings, session_factory)
        _ACTIVE_RUNNER.start()
    return "Telegram polling started in a managed background thread."


def stop_telegram_polling(*, actor: ActorPrincipal) -> str:
    """Signal the managed poller to stop; callers never wait on network I/O."""
    require_owner(actor)
    with _RUNNER_LOCK:
        if _ACTIVE_RUNNER is None or not _ACTIVE_RUNNER.alive:
            return "Telegram polling is not running."
        _ACTIVE_RUNNER.stop()
    return "Telegram polling is stopping after its current bounded API request."


def telegram_polling_status() -> tuple[str, str | None]:
    with _RUNNER_LOCK:
        runner = _ACTIVE_RUNNER
        if runner is None or not runner.alive:
            return "stopped", None
        return ("stopping" if runner.stopping else "running"), runner.last_error


def get_last_telegram_message(
    session: Session,
) -> TelegramInboundMessage | None:
    return session.scalar(
        select(TelegramInboundMessage)
        .order_by(
            TelegramInboundMessage.created_at.desc(),
            TelegramInboundMessage.id.desc(),
        )
        .limit(1)
    )


def main() -> int:
    """Run the standalone polling worker until Ctrl+C requests shutdown."""
    if len(sys.argv) != 2 or sys.argv[1] != "--poll":
        print("Usage: python -m integrations.telegram_bot --poll")
        return 2
    from backend.database import initialize_database

    try:
        config = load_telegram_config()
        runner = TelegramPollingRunner(config)
        initialize_database()
    except (TelegramConfigurationError, RuntimeError) as exc:
        print(str(exc))
        return 1
    runner.start()
    print("OrderPilot Telegram polling is running. Press Ctrl+C to stop.")
    try:
        while runner.alive:
            time.sleep(0.5)
    except KeyboardInterrupt:
        runner.stop()
        while runner.alive:
            time.sleep(0.1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
