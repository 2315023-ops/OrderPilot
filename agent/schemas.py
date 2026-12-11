"""Validated request and result contracts for agent workflows."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agent.message_parser import Intent, Language

ProviderMode = Literal["Real AI", "Demo Mode", "Unavailable"]
ExecutionStatus = Literal[
    "parsed",
    "awaiting_details",
    "awaiting_owner",
    "draft_ready",
    "completed",
    "failed",
]


class AgentContext(BaseModel):
    """Trusted context supplied by an authenticated channel or an owner."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    channel: str | None = Field(default=None, min_length=1, max_length=32)
    verified_customer_id: int | None = Field(default=None, gt=0)
    conversation_id: int | None = Field(default=None, gt=0)
    verified_order_number: str | None = Field(default=None, min_length=1, max_length=64)
    request_id: str | None = Field(default=None, min_length=1, max_length=128)


class WorkflowResult(BaseModel):
    """Safe, structured result of parsing and routing a customer message."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    intent: Intent
    detected_language: Language
    workflow_name: str
    customer_id: int | None = None
    order_id: int | None = None
    extracted_data: dict[str, Any] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)
    customer_response: str | None = None
    owner_notification: str | None = None
    approval_required: bool = False
    approval_id: int | None = None
    safety_flagged: bool = False
    safety_flags: list[str] = Field(default_factory=list)
    next_action: str
    execution_status: ExecutionStatus
    provider_mode: ProviderMode
    execution_summary: str
