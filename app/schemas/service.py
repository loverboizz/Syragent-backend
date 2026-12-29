"""
Pydantic Schemas for Service entity.

Handles validation of service_url using Pydantic's built-in
HttpUrl type to ensure only valid URLs are accepted, and strictly validates
`widget_config` to prevent Stored XSS on embedded enterprise websites.
"""

import re
import uuid
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")


class WidgetConfigSchema(BaseModel):
    """Strict schema for Service.widget_config (prevents Stored XSS & oversized JSONB)."""

    model_config = ConfigDict(extra="ignore")

    agent_name: str | None = Field(default=None, max_length=100)
    avatar_type: Literal["emoji", "image"] | None = None
    avatar_value: str | None = Field(default=None, max_length=500)
    primary_color: str | None = Field(default=None, max_length=16)
    subtitle: str | None = Field(default=None, max_length=150)
    greeting: str | None = Field(default=None, max_length=1000)
    position: Literal["left", "right"] | None = None
    starter_prompts: list[str] | None = Field(default=None, max_length=10)

    @field_validator("primary_color")
    @classmethod
    def _validate_color(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return v
        cleaned = v.strip()
        if not _HEX_COLOR_RE.match(cleaned):
            raise ValueError("primary_color phải là mã màu hex hợp lệ (ví dụ: #0284c7).")
        return cleaned

    @field_validator("starter_prompts")
    @classmethod
    def _validate_prompts(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        cleaned = [p.strip()[:200] for p in v if isinstance(p, str) and p.strip()]
        return cleaned[:10]

    @model_validator(mode="after")
    def _validate_avatar_url(self) -> "WidgetConfigSchema":
        if self.avatar_type == "image" and self.avatar_value:
            raw = self.avatar_value.strip()
            parts = urlsplit(raw)
            if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
                raise ValueError("avatar_value phải là URL http:// hoặc https:// hợp lệ khi avatar_type='image'.")
            if any(ch in raw for ch in ('"', "'", "<", ">")):
                raise ValueError("avatar_value chứa ký tự không hợp lệ.")
            self.avatar_value = raw
        return self


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------
class ServiceCreate(BaseModel):
    """
    Schema for creating a new Service.

    `service_url` uses Pydantic's HttpUrl validator to ensure the
    landing page URL is well-formed. This URL is later used for
    CORS/domain whitelisting when the chat widget makes requests.
    """

    name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        examples=["ACME Customer Support"],
    )
    code: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$",  # slug format
        description="Unique machine-friendly code (lowercase, hyphens only)",
        examples=["acme-support"],
    )
    service_url: HttpUrl = Field(
        ...,
        description="Landing page URL where the chat widget will be embedded",
        examples=["https://support.acme.com"],
    )
    is_active: bool = Field(default=True)
    widget_config: WidgetConfigSchema | None = Field(
        default=None,
        description="Custom widget styling, greeting, avatar, and prompts",
    )


class ServiceUpdate(BaseModel):
    """Partial update schema — all fields optional."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    code: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$",
    )
    service_url: HttpUrl | None = None
    is_active: bool | None = None
    widget_config: WidgetConfigSchema | None = None
    require_verified_identity: bool | None = None


class ServiceWidgetConfigUpdate(BaseModel):
    """Dedicated schema for updating Widget appearance (gated by widget:update permission)."""

    widget_config: WidgetConfigSchema = Field(
        ...,
        description="Custom widget styling, greeting, avatar, position, and starter prompts",
    )


# ---------------------------------------------------------------------------
# Response Schemas
# ---------------------------------------------------------------------------
class ServiceResponse(BaseModel):
    """Schema returned to the client after Service CRUD operations."""

    id: uuid.UUID
    company_id: uuid.UUID
    name: str
    code: str
    service_url: str  # Serialized as plain string for JSON responses
    is_active: bool
    widget_config: dict | None = None
    monthly_token_limit: int | None = None
    require_verified_identity: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ServiceIdentityConfigResponse(BaseModel):
    """Per-service enterprise identity verification configuration (gated by service:update)."""

    service_id: uuid.UUID
    service_code: str
    identity_secret: str
    require_verified_identity: bool = False


from app.schemas.agent import AgentResponse  # noqa: E402


class ServiceDetailResponse(ServiceResponse):
    """Detailed Service schema including the 1-to-1 attached AI Agent (if configured)."""

    agent: AgentResponse | None = None


class ServiceIdentityVerifyRequest(BaseModel):
    """Admin pastes a real identity JWT to diagnose integration problems (stateless)."""

    token: str = Field(..., max_length=4096)


class ServiceIdentityVerifyResponse(BaseModel):
    valid: bool
    code: str
    message: str
    claims: dict | None = None
    expires_in_seconds: int | None = None
