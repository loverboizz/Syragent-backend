"""
Pydantic Schemas for Conversation Management.
"""

import uuid
from datetime import datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class ChatMessageResponse(BaseModel):
    """Schema for individual message in transcript."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    session_id: uuid.UUID
    role: str
    content: str
    sources: list[dict] | None = None
    traces: dict | None = None
    feedback: str | None = None
    created_at: datetime


class ConversationSessionResponse(BaseModel):
    """Summary schema for conversation session listing."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    service_id: uuid.UUID
    service_name: str | None = None
    service_code: str | None = None
    visitor_id: str
    external_user_id: str | None = None
    external_user_name: str | None = None
    external_user_email: str | None = None
    external_user_role: str | None = None
    title: str | None = None
    status: str
    message_count: int
    last_active_at: datetime
    created_at: datetime
    updated_at: datetime
    last_message_preview: str | None = None


class ConversationDetailResponse(ConversationSessionResponse):
    """Full detail schema including entire message transcript."""
    agent_id: uuid.UUID | None = None
    messages: list[ChatMessageResponse] = []


class MessageFeedbackRequest(BaseModel):
    """Customer thumbs-up / thumbs-down feedback on an assistant reply."""
    visitor_id: str = Field(default="", max_length=128)
    feedback: Literal["up", "down"] | None = Field(
        default=None,
        description="'up' for helpful, 'down' for unhelpful, or null to clear rating",
    )


class MessageFeedbackResponse(BaseModel):
    """Confirmation returned after updating message feedback."""
    message_id: uuid.UUID
    feedback: str | None = None


class ConversationUpdate(BaseModel):
    """Update conversation session status or title."""
    status: str | None = Field(None, pattern=r"^(active|resolved|needs_support)$")
    title: str | None = Field(None, max_length=255)


class VisitorHistoryResponse(BaseModel):
    """Schema returned to the public widget when loading visitor history."""
    session_id: uuid.UUID | None = None
    status: str = "active"
    messages: list[ChatMessageResponse] = []

