"""
Pydantic v2 Schemas for Tier Subscriptions & PayOS Billing Endpoints.
"""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.core.plans import BillingCycle, PlanCode


class PlanItemResponse(BaseModel):
    code: str
    name: str
    tagline: str
    badge: str | None = None
    rank: int
    price_monthly_vnd: int
    price_yearly_vnd: int
    yearly_discount_pct: int
    monthly_token_limit: int
    monthly_request_limit: int
    features: list[str]
    is_popular: bool = False


class SubscriptionResponse(BaseModel):
    company_id: uuid.UUID
    plan_code: str
    plan_name: str
    billing_cycle: str
    status: str
    current_period_start: datetime | None = None
    current_period_end: datetime | None = None
    days_remaining: int | None = None
    pending_plan_code: str | None = None
    pending_billing_cycle: str | None = None

    # Synchronized quota & current-month usage snapshot
    monthly_token_limit: int
    monthly_request_limit: int
    month_tokens_used: int
    month_requests_used: int
    token_usage_pct: float
    request_usage_pct: float
    enforcement_mode: str

    # Gateway readiness metadata
    payos_configured: bool
    sandbox_mode: bool
    demo_amount_override: int = 0


class CheckoutRequest(BaseModel):
    plan_code: PlanCode = Field(..., description="Gói Tier muốn nâng cấp hoặc gia hạn")
    billing_cycle: BillingCycle = Field(
        default=BillingCycle.MONTHLY,
        description="Chu kỳ thanh toán: MONTHLY (30 ngày) hoặc YEARLY (365 ngày)",
    )


class DowngradeRequest(BaseModel):
    target_plan_code: PlanCode = Field(default=PlanCode.STARTER)
    immediate: bool = Field(
        default=False,
        description="True = hạ về STARTER ngay lập tức; False = lên lịch hạ khi hết chu kỳ hiện tại",
    )


class PaymentOrderResponse(BaseModel):
    id: uuid.UUID
    company_id: uuid.UUID
    order_code: int
    order_type: str
    plan_code: str
    plan_name: str
    billing_cycle: str
    amount_vnd: int
    currency: str
    status: str
    provider: str
    provider_payment_link_id: str | None = None
    checkout_url: str | None = None
    qr_code: str | None = None
    provider_reference: str | None = None
    description: str | None = None
    expires_at: datetime | None = None
    paid_at: datetime | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PaymentOrderListResponse(BaseModel):
    items: list[PaymentOrderResponse]
    total: int
    limit: int
    offset: int
