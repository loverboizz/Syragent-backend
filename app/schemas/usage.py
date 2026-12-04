"""
Pydantic Schemas for Usage Analytics, Metering Logs & Quota Configuration.
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.models.usage import QuotaEnforcementMode


class UsageSummaryResponse(BaseModel):
    days: int
    total_tokens: int
    prompt_tokens: int
    completion_tokens: int
    total_requests: int
    successful_requests: int
    failed_requests: int
    blocked_requests: int
    estimated_cost_usd: float
    estimated_cost_vnd: int
    avg_latency_ms: float

    # Current calendar month quota status
    month_tokens_used: int
    month_requests_used: int
    monthly_token_limit: int
    monthly_request_limit: int
    token_usage_pct: float
    request_usage_pct: float
    warning_threshold_pct: int
    plan_name: str
    enforcement_mode: str
    quota_status: Literal["OK", "WARNING", "EXCEEDED"]


class UsageTimeseriesPoint(BaseModel):
    date: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    requests: int
    estimated_cost_usd: float


class UsageModelBreakdownItem(BaseModel):
    model_name: str
    llm_provider: str
    requests: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    estimated_cost_usd: float
    avg_latency_ms: float
    share_pct: float


class UsageServiceBreakdownItem(BaseModel):
    service_id: uuid.UUID | None
    service_name: str
    service_code: str | None
    requests: int
    total_tokens: int
    estimated_cost_usd: float
    monthly_token_limit: int | None
    month_tokens_used: int
    share_pct: float


class UsageBreakdownResponse(BaseModel):
    days: int
    by_model: list[UsageModelBreakdownItem]
    by_service: list[UsageServiceBreakdownItem]


class UsageLogItemResponse(BaseModel):
    id: uuid.UUID
    service_id: uuid.UUID | None
    service_name: str | None = None
    agent_id: uuid.UUID | None
    operation_type: str
    llm_provider: str
    model_name: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    estimated_cost_usd: float
    latency_ms: float
    is_estimated: bool
    status: str
    created_at: datetime


class UsageLogsPageResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[UsageLogItemResponse]


class ServiceQuotaItem(BaseModel):
    service_id: uuid.UUID
    service_name: str
    service_code: str
    monthly_token_limit: int | None
    month_tokens_used: int


class QuotaConfigResponse(BaseModel):
    company_id: uuid.UUID
    plan_name: str
    monthly_token_limit: int
    monthly_request_limit: int
    warning_threshold_pct: int
    enforcement_mode: str
    month_tokens_used: int
    month_requests_used: int
    updated_at: datetime | None = None
    service_quotas: list[ServiceQuotaItem] = Field(default_factory=list)


class ServiceQuotaUpdateItem(BaseModel):
    service_id: uuid.UUID
    monthly_token_limit: int | None = Field(
        default=None,
        ge=1000,
        description="Per-service monthly token cap (null = inherit company quota)",
    )


class QuotaConfigUpdate(BaseModel):
    plan_name: Literal["STARTER", "PRO", "ENTERPRISE"] | None = None
    monthly_token_limit: int | None = Field(default=None, ge=10_000, le=1_000_000_000)
    monthly_request_limit: int | None = Field(default=None, ge=100, le=10_000_000)
    warning_threshold_pct: int | None = Field(default=None, ge=50, le=99)
    enforcement_mode: QuotaEnforcementMode | None = None
    service_quotas: list[ServiceQuotaUpdateItem] | None = None
