"""
Pydantic Schemas for AgentTool entity.
Used for creating, updating, querying, and testing custom enterprise API tools.
"""

import uuid
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------
class HttpMethodEnum(str, Enum):
    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    DELETE = "DELETE"


class ToolActionTypeEnum(str, Enum):
    SYNC = "SYNC"                  # Real-time / Read (lookup_order, check_stock)
    ASYNC_TICKET = "ASYNC_TICKET"  # Delayed / Approval required (refund, warranty)


# ---------------------------------------------------------------------------
# Base & Create/Update Schemas
# ---------------------------------------------------------------------------
class AgentToolBase(BaseModel):
    name: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="TÃªn hÃ m nháº­n dáº¡ng (vd: lookup_order, check_stock)",
        examples=["lookup_order"],
    )
    description: str = Field(
        ...,
        min_length=1,
        description="MÃ´ táº£ cÃ´ng dá»¥ng vÃ  khi nÃ o Agent nÃªn gá»i hÃ m nÃ y",
        examples=["Tra cá»©u thÃ´ng tin tráº¡ng thÃ¡i vÃ  ngÆ°á»i giao hÃ ng cá»§a Ä‘Æ¡n hÃ ng"],
    )
    parameters_schema: dict[str, Any] = Field(
        default_factory=dict,
        description="JSON Schema chuáº©n mÃ´ táº£ cÃ¡c tham sá»‘ Ä‘áº§u vÃ o cá»§a hÃ m",
        examples=[{
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "MÃ£ Ä‘Æ¡n hÃ ng cáº§n tra cá»©u (vd: #DH123)"}
            },
            "required": ["order_id"]
        }],
    )
    action_type: ToolActionTypeEnum = Field(
        default=ToolActionTypeEnum.SYNC,
        description="SYNC (tá»©c thá»i) hoáº·c ASYNC_TICKET (táº¡o phiáº¿u chá» duyá»‡t)",
    )
    endpoint_url: str = Field(
        ...,
        min_length=1,
        max_length=2048,
        description="URL API cá»§a doanh nghiá»‡p (há»— trá»£ cáº£ http vÃ  https, cháº¥p nháº­n IP Private/Localhost)",
        examples=["https://api.shop.com/v1/orders/{order_id}", "http://127.0.0.1:8001/orders"],
    )
    http_method: HttpMethodEnum = Field(
        default=HttpMethodEnum.POST,
        description="PhÆ°Æ¡ng thá»©c HTTP",
    )
    is_active: bool = Field(
        default=True,
        description="Tráº¡ng thÃ¡i kÃ­ch hoáº¡t cÃ´ng cá»¥",
    )


class AgentToolCreate(AgentToolBase):
    headers: dict[str, str] | None = Field(
        default=None,
        description="Headers xÃ¡c thá»±c (Authorization: Bearer ..., X-API-Key) dáº¡ng plaintext. Sáº½ Ä‘Æ°á»£c mÃ£ hÃ³a Fernet trÆ°á»›c khi lÆ°u.",
    )


class AgentToolUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, min_length=1)
    parameters_schema: dict[str, Any] | None = None
    action_type: ToolActionTypeEnum | None = None
    endpoint_url: str | None = Field(default=None, min_length=1, max_length=2048)
    http_method: HttpMethodEnum | None = None
    headers: dict[str, str] | None = None
    is_active: bool | None = None


# ---------------------------------------------------------------------------
# Response Schemas
# ---------------------------------------------------------------------------
class AgentToolResponse(AgentToolBase):
    id: uuid.UUID
    agent_id: uuid.UUID
    has_headers: bool = Field(
        default=False,
        description="True náº¿u cÃ´ng cá»¥ cÃ³ cáº¥u hÃ¬nh Auth Headers (khÃ´ng lá»™ token ra ngoÃ i)",
    )
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Test Tool Schemas
# ---------------------------------------------------------------------------
class AgentToolTestUser(BaseModel):
    """Simulated end-user for dashboard tool tests (never persisted)."""

    user_id: str = Field(..., min_length=1, max_length=90)
    email: str | None = Field(default=None, max_length=255)
    name: str | None = Field(default=None, max_length=255)
    role: str | None = Field(default=None, max_length=64)


class AgentToolTestRequest(BaseModel):
    test_user: AgentToolTestUser | None = None
    test_parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="CÃ¡c tham sá»‘ máº«u Ä‘á»ƒ test thá»­ káº¿t ná»‘i API doanh nghiá»‡p",
        examples=[{"order_id": "DH12345"}],
    )


class AgentToolTestResponse(BaseModel):
    success: bool
    status_code: int | None = None
    response_time_ms: float | None = None
    data: Any = None
    error: str | None = None


