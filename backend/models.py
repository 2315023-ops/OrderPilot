"""SQLAlchemy ORM models for OrderPilot."""

import re
from datetime import date, datetime, time, timezone
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Time,
    UniqueConstraint,
    event,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from backend.database import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Customer(Base):
    __tablename__ = "customers"
    __table_args__ = (
        Index("ix_customers_name", "name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(32), index=True)
    address: Mapped[str | None] = mapped_column(Text)
    preferred_language: Mapped[str] = mapped_column(
        String(16), nullable=False, default="en", server_default="en"
    )
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.current_timestamp(),
    )

    orders: Mapped[list["Order"]] = relationship(back_populates="customer")
    conversations: Mapped[list["Conversation"]] = relationship(
        back_populates="customer"
    )


class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(Text)
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    unit: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unit", server_default="unit"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1", index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.current_timestamp(),
    )

    orders: Mapped[list["Order"]] = relationship(back_populates="product")

    __table_args__ = (
        CheckConstraint("price >= 0", name="ck_products_price_nonnegative"),
    )


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_orders_quantity_positive"),
        CheckConstraint(
            "unit_price >= 0 AND total_amount >= 0 AND advance_amount >= 0 "
            "AND paid_amount >= 0 AND balance_amount >= 0",
            name="ck_orders_amounts_nonnegative",
        ),
        CheckConstraint(
            "advance_amount <= paid_amount AND paid_amount <= total_amount",
            name="ck_orders_payment_amounts_in_range",
        ),
        CheckConstraint(
            "abs(balance_amount - (total_amount - paid_amount)) < 0.005",
            name="ck_orders_balance_matches_paid_amount",
        ),
        CheckConstraint(
            "payment_status IN ('pending', 'partially_paid', 'paid', 'refunded')",
            name="ck_orders_payment_status",
        ),
        CheckConstraint(
            "order_status IN ('new', 'awaiting_details', 'awaiting_approval', "
            "'confirmed', 'in_preparation', 'ready', 'delivered', 'cancelled')",
            name="ck_orders_status",
        ),
        Index("ix_orders_status_delivery_date", "order_status", "delivery_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_number: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    customer_id: Mapped[int] = mapped_column(
        ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 3), nullable=False)
    unit: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unit", server_default="unit"
    )
    delivery_date: Mapped[date | None] = mapped_column(Date, index=True)
    delivery_time: Mapped[time | None] = mapped_column(Time)
    delivery_address: Mapped[str | None] = mapped_column(Text)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    advance_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0"
    )
    paid_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0"
    )
    balance_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0"
    )
    payment_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending", index=True
    )
    order_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="new", server_default="new", index=True
    )
    notes: Mapped[str | None] = mapped_column(Text)
    cancellation_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.current_timestamp(),
    )

    customer: Mapped["Customer"] = relationship(back_populates="orders")
    product: Mapped["Product"] = relationship(back_populates="orders")
    payments: Mapped[list["Payment"]] = relationship(back_populates="order")
    approvals: Mapped[list["Approval"]] = relationship(back_populates="order")
    reminders: Mapped[list["Reminder"]] = relationship(back_populates="order")
    google_sheets_sync: Mapped["GoogleSheetsSync | None"] = relationship(
        back_populates="order", uselist=False
    )


@event.listens_for(Order, "before_insert")
@event.listens_for(Order, "before_update")
def update_order_balance(_mapper, _connection, order: Order) -> None:
    """Keep the stored balance derived from the order's total and payments."""
    if order.total_amount is not None:
        paid_amount = order.paid_amount or Decimal("0.00")
        order.balance_amount = (order.total_amount - paid_amount).quantize(
            Decimal("0.01")
        )


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        CheckConstraint("status IN ('open', 'closed')", name="ck_conversations_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(
        ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="open", server_default="open", index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.current_timestamp(),
    )

    customer: Mapped["Customer"] = relationship(back_populates="conversations")
    messages: Mapped[list["Message"]] = relationship(back_populates="conversation")


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint(
            "sender IN ('customer', 'agent', 'system')", name="ck_messages_sender"
        ),
        UniqueConstraint(
            "conversation_id",
            "external_message_id",
            name="uq_messages_conversation_external_id",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    external_message_id: Mapped[str | None] = mapped_column(String(128), index=True)
    sender: Mapped[str] = mapped_column(String(16), nullable=False)
    message_text: Mapped[str] = mapped_column(Text, nullable=False)
    detected_language: Mapped[str | None] = mapped_column(String(16))
    detected_intent: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )

    conversation: Mapped["Conversation"] = relationship(back_populates="messages")


class TelegramIdentityLink(Base):
    __tablename__ = "telegram_identity_links"
    __table_args__ = (
        UniqueConstraint(
            "customer_id", name="uq_telegram_identity_link_customer"
        ),
        CheckConstraint(
            "link_status IN ('pending', 'linked', 'rejected')",
            name="ck_telegram_identity_link_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_user_id: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    chat_id: Mapped[str] = mapped_column(String(64), nullable=False)
    customer_id: Mapped[int | None] = mapped_column(
        ForeignKey("customers.id", ondelete="RESTRICT"), index=True
    )
    link_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    verified_by: Mapped[str | None] = mapped_column(String(128))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.current_timestamp(),
    )


class TelegramInboundMessage(Base):
    __tablename__ = "telegram_inbound_messages"
    __table_args__ = (
        UniqueConstraint(
            "chat_id", "message_id", name="uq_telegram_chat_message"
        ),
        CheckConstraint(
            "processing_status IN ('processing', 'processed', 'failed')",
            name="ck_telegram_processing_status",
        ),
        CheckConstraint(
            "delivery_status IN ('not_sent', 'queued', 'sending', 'sent', 'failed')",
            name="ck_telegram_delivery_status",
        ),
        Index("ix_telegram_inbound_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    chat_id: Mapped[str] = mapped_column(String(64), nullable=False)
    message_id: Mapped[str] = mapped_column(String(64), nullable=False)
    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="RESTRICT"), index=True
    )
    message_text: Mapped[str] = mapped_column(Text, nullable=False)
    processing_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="processing", server_default="processing"
    )
    delivery_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="not_sent", server_default="not_sent"
    )
    owner_notification_status: Mapped[str | None] = mapped_column(String(16))
    reply_text: Mapped[str | None] = mapped_column(Text)
    workflow_intent: Mapped[str | None] = mapped_column(String(64))
    workflow_status: Mapped[str | None] = mapped_column(String(32))
    approval_id: Mapped[int | None] = mapped_column(
        ForeignKey("approvals.id", ondelete="RESTRICT")
    )
    error_category: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.current_timestamp(),
    )


class TelegramPollingState(Base):
    __tablename__ = "telegram_polling_state"

    state_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    last_update_id: Mapped[int] = mapped_column(nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.current_timestamp(),
    )


class Payment(Base):
    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint("amount >= 0", name="ck_payments_amount_nonnegative"),
        CheckConstraint(
            "payment_status IN ('pending', 'completed', 'failed', 'refunded')",
            name="ck_payments_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    payment_method: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unspecified", server_default="unspecified"
    )
    payment_reference: Mapped[str | None] = mapped_column(String(128))
    payment_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending", index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )

    order: Mapped["Order"] = relationship(back_populates="payments")


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint(
            "approval_status IN ('pending', 'processing', 'approved', "
            "'rejected', 'cancelled')",
            name="ck_approvals_status",
        ),
        Index("ix_approvals_status_expiry", "approval_status", "expires_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    action_type: Mapped[str] = mapped_column(String(64), nullable=False)
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    requested_by_role: Mapped[str] = mapped_column(
        String(16), nullable=False, default="legacy", server_default="legacy"
    )
    entity_type: Mapped[str | None] = mapped_column(String(64))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    request_key: Mapped[str | None] = mapped_column(
        String(64), unique=True, index=True
    )
    request_details: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    approval_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending", index=True
    )
    approved_by: Mapped[str | None] = mapped_column(String(128))
    decided_by: Mapped[str | None] = mapped_column(String(128))
    decision_reason: Mapped[str | None] = mapped_column(Text)
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    execution_result: Mapped[str | None] = mapped_column(String(32))
    execution_details: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.current_timestamp(),
    )

    order: Mapped["Order"] = relationship(back_populates="approvals")


class Reminder(Base):
    __tablename__ = "reminders"
    __table_args__ = (
        CheckConstraint(
            "status IN ('scheduled', 'sent', 'failed', 'cancelled')",
            name="ck_reminders_status",
        ),
        CheckConstraint(
            "delivery_status IN ('pending', 'sending', 'sent', 'retry', "
            "'failed', 'cancelled')",
            name="ck_reminders_delivery_status",
        ),
        Index("ix_reminders_status_scheduled_at", "status", "scheduled_at"),
        Index("ix_reminders_retry_due", "delivery_status", "next_retry_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    reminder_type: Mapped[str] = mapped_column(String(64), nullable=False)
    reminder_key: Mapped[str | None] = mapped_column(
        String(160), unique=True, index=True
    )
    delivery_channel: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", server_default="pending"
    )
    delivery_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    scheduled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_reason: Mapped[str | None] = mapped_column(Text)
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="scheduled", server_default="scheduled", index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )

    order: Mapped["Order"] = relationship(back_populates="reminders")


class DailyBusinessSummaryRecord(Base):
    __tablename__ = "daily_business_summaries"
    __table_args__ = (
        CheckConstraint(
            "delivery_status IN ('pending', 'sending', 'sent', 'retry', 'failed')",
            name="ck_daily_summary_delivery_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    report_date: Mapped[date] = mapped_column(
        Date, nullable=False, unique=True, index=True
    )
    summary_json: Mapped[str] = mapped_column(Text, nullable=False)
    delivery_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    delivery_attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_reason: Mapped[str | None] = mapped_column(Text)
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )


class AutomationJobRun(Base):
    __tablename__ = "automation_job_runs"
    __table_args__ = (
        UniqueConstraint(
            "job_name", "run_key", name="uq_automation_job_run_key"
        ),
        CheckConstraint(
            "run_status IN ('running', 'completed', 'failed')",
            name="ck_automation_job_run_status",
        ),
        Index("ix_automation_job_runs_started_at", "started_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    job_name: Mapped[str] = mapped_column(String(64), nullable=False)
    run_key: Mapped[str] = mapped_column(String(96), nullable=False)
    run_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="running", server_default="running"
    )
    result_summary: Mapped[str | None] = mapped_column(String(512))
    error_category: Mapped[str | None] = mapped_column(String(64))
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AutomationSchedulerState(Base):
    __tablename__ = "automation_scheduler_state"
    __table_args__ = (
        CheckConstraint(
            "state_status IN ('running', 'stopped')",
            name="ck_automation_scheduler_state_status",
        ),
    )

    state_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    state_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="stopped", server_default="stopped"
    )
    process_id: Mapped[str | None] = mapped_column(String(32))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_entity", "entity_type", "entity_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    result: Mapped[str] = mapped_column(
        String(32), nullable=False, default="success", server_default="success"
    )
    actor_id: Mapped[str | None] = mapped_column(String(128))
    actor_role: Mapped[str | None] = mapped_column(String(16))
    approval_status: Mapped[str | None] = mapped_column(String(16))
    approver_id: Mapped[str | None] = mapped_column(String(128))
    error_category: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.current_timestamp(),
        index=True,
    )


_SENSITIVE_SETTING_PARTS = (
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "credential",
    "private_key",
    "access_key",
)


class AgentSetting(Base):
    __tablename__ = "agent_settings"
    __table_args__ = (
        CheckConstraint(
            "lower(setting_key) NOT LIKE '%api_key%' "
            "AND lower(setting_key) NOT LIKE '%apikey%' "
            "AND lower(setting_key) NOT LIKE '%token%' "
            "AND lower(setting_key) NOT LIKE '%secret%' "
            "AND lower(setting_key) NOT LIKE '%password%' "
            "AND lower(setting_key) NOT LIKE '%credential%' "
            "AND lower(setting_key) NOT LIKE '%private_key%' "
            "AND lower(setting_key) NOT LIKE '%access_key%'",
            name="ck_agent_settings_no_credential_keys",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    setting_key: Mapped[str] = mapped_column(
        String(100), nullable=False, unique=True, index=True
    )
    setting_value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.current_timestamp(),
    )

    @validates("setting_key")
    def reject_credential_setting_keys(self, _key: str, value: str) -> str:
        normalized = re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_")
        if not normalized:
            raise ValueError("setting_key cannot be empty.")
        if any(part in normalized for part in _SENSITIVE_SETTING_PARTS):
            raise ValueError(
                "Sensitive credentials must be stored outside the database."
            )
        return value


class GoogleSheetsSync(Base):
    """Current synchronization state for one locally authoritative order."""

    __tablename__ = "google_sheets_sync"
    __table_args__ = (
        UniqueConstraint("order_id", name="uq_google_sheets_sync_order"),
        UniqueConstraint("order_number", name="uq_google_sheets_sync_order_number"),
        CheckConstraint(
            "sync_status IN ('pending', 'syncing', 'synced', 'failed')",
            name="ck_google_sheets_sync_status",
        ),
        Index("ix_google_sheets_sync_status", "sync_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False
    )
    order_number: Mapped[str] = mapped_column(String(64), nullable=False)
    sync_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_synced_order_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    last_synced_payload_hash: Mapped[str | None] = mapped_column(String(64))
    last_error_category: Mapped[str | None] = mapped_column(String(64))
    last_error_message: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.current_timestamp(),
    )

    order: Mapped["Order"] = relationship(back_populates="google_sheets_sync")


class GoogleSheetsIntegrationState(Base):
    """Persisted result of an actual connection check or confirmed sync."""

    __tablename__ = "google_sheets_integration_state"
    __table_args__ = (
        CheckConstraint(
            "connection_status IN ('unknown', 'connected', 'failed')",
            name="ck_google_sheets_connection_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    connection_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unknown", server_default="unknown"
    )
    config_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_category: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.current_timestamp(),
    )
