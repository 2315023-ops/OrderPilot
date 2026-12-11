"""Read conversation history only within a verified customer's scope."""

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.models import Conversation, Message

logger = logging.getLogger(__name__)


class ConversationServiceError(RuntimeError):
    """Raised when verified conversation context cannot be retrieved."""


@dataclass(frozen=True)
class ConversationMessageContext:
    sender: str
    text: str
    created_at: datetime


@dataclass(frozen=True)
class VerifiedConversationContext:
    conversation_id: int
    channel: str
    messages: tuple[ConversationMessageContext, ...]


def load_verified_conversation_context(
    session: Session,
    *,
    verified_customer_id: int | None,
    channel: str | None = None,
    conversation_id: int | None = None,
    limit: int = 8,
) -> VerifiedConversationContext | None:
    """Load recent messages from one open conversation owned by this customer.

    An unverified identity never triggers a history query. A supplied
    conversation ID is always constrained by the verified customer and channel.
    """
    if verified_customer_id is None:
        return None
    if verified_customer_id <= 0 or limit < 1 or limit > 50:
        raise ValueError("A valid customer ID and history limit are required.")

    conversation_statement = select(Conversation).where(
        Conversation.customer_id == verified_customer_id,
        Conversation.status == "open",
    )
    if channel:
        conversation_statement = conversation_statement.where(
            Conversation.channel == channel
        )
    if conversation_id is not None:
        conversation_statement = conversation_statement.where(
            Conversation.id == conversation_id
        )
    else:
        conversation_statement = conversation_statement.order_by(
            Conversation.updated_at.desc(), Conversation.id.desc()
        )

    try:
        conversation = session.scalar(conversation_statement.limit(1))
        if conversation is None:
            return None

        recent_messages = list(
            session.scalars(
                select(Message)
                .where(Message.conversation_id == conversation.id)
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(limit)
            ).all()
        )
    except SQLAlchemyError as exc:
        logger.exception("Could not retrieve verified conversation context")
        raise ConversationServiceError(
            "Unable to retrieve recent conversation context."
        ) from exc

    recent_messages.reverse()
    return VerifiedConversationContext(
        conversation_id=conversation.id,
        channel=conversation.channel,
        messages=tuple(
            ConversationMessageContext(
                sender=message.sender,
                text=message.message_text,
                created_at=message.created_at,
            )
            for message in recent_messages
        ),
    )
