"""
Usage Metering, Cost Calculation & Quota Guardrails Service.

Responsibilities:
  - Accurate USD cost calculation across Syragent's 6 Managed LLMs + Embedding model
  - Token fallback estimation when upstream providers omit usage metadata
  - Non-blocking persistence of `UsageLog` entries (isolated async DB session)
  - Monthly tenant & per-service quota enforcement (WARN_ONLY vs HARD_BLOCK)
"""

import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_factory
from app.models.service import Service
from app.models.usage import CompanyQuota, QuotaEnforcementMode, UsageLog

# USD per 1,000,000 tokens: (input_usd_per_1m, output_usd_per_1m)
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    # Google Gemini
    "models/gemini-3.6-flash": (0.15, 0.60),
    "gemini-3.6-flash": (0.15, 0.60),
    "google/gemini-3.6-flash": (0.15, 0.60),
    "models/gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-flash": (0.15, 0.60),
    "google/gemini-2.5-flash": (0.15, 0.60),
    "models/gemini-3.1-pro-preview": (1.25, 5.00),
    "gemini-3.1-pro-preview": (1.25, 5.00),
    "google/gemini-3.1-pro-preview": (1.25, 5.00),
    "models/gemini-2.5-pro": (1.25, 5.00),
    "gemini-2.5-pro": (1.25, 5.00),
    "google/gemini-2.5-pro": (1.25, 5.00),
    # OpenAI
    "gpt-4o-mini": (0.15, 0.60),
    "openai/gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "openai/gpt-4o": (2.50, 10.00),
    # Anthropic
    "claude-3-5-sonnet-latest": (3.00, 15.00),
    "anthropic/claude-3.5-sonnet": (3.00, 15.00),
    "anthropic/claude-sonnet-5.5": (3.00, 15.00),
    "claude-3-5-haiku-latest": (0.80, 4.00),
    "anthropic/claude-3.5-haiku": (0.80, 4.00),
    "anthropic/claude-haiku-5.5": (0.80, 4.00),
    # DeepSeek
    "deepseek-chat": (0.14, 0.28),
    "deepseek/deepseek-chat": (0.14, 0.28),
    # Embeddings
    "gemini-embedding-001": (0.02, 0.00),
    "models/gemini-embedding-001": (0.02, 0.00),
    "google/gemini-embedding-001": (0.02, 0.00),
    "text-embedding-004": (0.02, 0.00),
}

DEFAULT_PRICING_PER_1M: tuple[float, float] = (0.20, 0.80)
USD_TO_VND_RATE: int = 25_400


def estimate_tokens(text: str | None) -> int:
    """Fast character-based fallback token estimator (~4 chars/token for mixed VI/EN)."""
    if not text:
        return 0
    cleaned = text.strip()
    if not cleaned:
        return 0
    return max(1, len(cleaned) // 4)


def calculate_cost_usd(
    model_name: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> Decimal:
    """Compute estimated USD cost rounded to 6 decimal places."""
    key = (model_name or "").strip().lower()
    in_price, out_price = MODEL_PRICING_PER_1M.get(key, DEFAULT_PRICING_PER_1M)
    cost = (
        (Decimal(max(0, prompt_tokens)) * Decimal(str(in_price)))
        + (Decimal(max(0, completion_tokens)) * Decimal(str(out_price)))
    ) / Decimal("1000000")
    return cost.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def get_month_start_utc(now: datetime | None = None) -> datetime:
    """Return the first instant of the current UTC calendar month."""
    ref = now or datetime.now(timezone.utc)
    return ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def get_or_create_company_quota(
    db: AsyncSession,
    company_id: uuid.UUID,
) -> CompanyQuota:
    """Fetch a company's quota row, auto-creating default STARTER limits if absent."""
    res = await db.execute(
        select(CompanyQuota).where(CompanyQuota.company_id == company_id)
    )
    quota = res.scalar_one_or_none()
    if quota:
        return quota

    quota = CompanyQuota(
        company_id=company_id,
        plan_name="STARTER",
        monthly_token_limit=1_000_000,
        monthly_request_limit=5_000,
        warning_threshold_pct=80,
        enforcement_mode=QuotaEnforcementMode.WARN_ONLY.value,
    )
    try:
        async with db.begin_nested():
            db.add(quota)
            await db.flush()
        return quota
    except IntegrityError:
        res = await db.execute(
            select(CompanyQuota).where(CompanyQuota.company_id == company_id)
        )
        existing = res.scalar_one_or_none()
        if existing is not None:
            return existing
        raise


async def check_quota_allowed(
    db: AsyncSession,
    company_id: uuid.UUID,
    service_id: uuid.UUID | None = None,
) -> tuple[bool, str | None, dict[str, Any]]:
    """
    Evaluate whether an AI request is allowed under the tenant's monthly quota
    and optional per-service token limit.

    Returns:
      (allowed: bool, message: str | None, meta: dict)
    """
    # Ensure expired paid subscriptions revert to STARTER before evaluating limits
    from app.services.billing_service import check_and_sync_company_expiration

    await check_and_sync_company_expiration(db, company_id)
    quota = await get_or_create_company_quota(db, company_id)
    month_start = get_month_start_utc()

    # Aggregate company month-to-date usage (exclude previously blocked logs)
    comp_stmt = select(
        func.coalesce(func.sum(UsageLog.total_tokens), 0),
        func.count(UsageLog.id),
    ).where(
        UsageLog.company_id == company_id,
        UsageLog.created_at >= month_start,
        UsageLog.status != "quota_exceeded",
    )
    comp_tokens, comp_requests = (await db.execute(comp_stmt)).one()
    comp_tokens = int(comp_tokens or 0)
    comp_requests = int(comp_requests or 0)

    token_pct = (
        round((comp_tokens / quota.monthly_token_limit) * 100, 2)
        if quota.monthly_token_limit > 0
        else 0.0
    )
    req_pct = (
        round((comp_requests / quota.monthly_request_limit) * 100, 2)
        if quota.monthly_request_limit > 0
        else 0.0
    )

    meta: dict[str, Any] = {
        "company_tokens_used": comp_tokens,
        "company_token_limit": quota.monthly_token_limit,
        "company_requests_used": comp_requests,
        "company_request_limit": quota.monthly_request_limit,
        "token_usage_pct": token_pct,
        "request_usage_pct": req_pct,
        "enforcement_mode": quota.enforcement_mode,
    }

    exceeded_reason: str | None = None
    if quota.monthly_token_limit > 0 and comp_tokens >= quota.monthly_token_limit:
        exceeded_reason = (
            f"Doanh nghiệp đã đạt hạn mức {quota.monthly_token_limit:,} tokens trong tháng này."
        )
    elif quota.monthly_request_limit > 0 and comp_requests >= quota.monthly_request_limit:
        exceeded_reason = (
            f"Doanh nghiệp đã đạt hạn mức {quota.monthly_request_limit:,} lượt gọi AI trong tháng này."
        )

    # Check optional per-service token limit
    if not exceeded_reason and service_id is not None:
        svc_limit_res = await db.execute(
            select(Service.monthly_token_limit, Service.name).where(Service.id == service_id)
        )
        row = svc_limit_res.first()
        if row and row[0] and row[0] > 0:
            svc_limit, svc_name = int(row[0]), row[1]
            svc_tokens_stmt = select(func.coalesce(func.sum(UsageLog.total_tokens), 0)).where(
                UsageLog.service_id == service_id,
                UsageLog.created_at >= month_start,
                UsageLog.status != "quota_exceeded",
            )
            svc_tokens = int((await db.execute(svc_tokens_stmt)).scalar() or 0)
            meta["service_tokens_used"] = svc_tokens
            meta["service_token_limit"] = svc_limit
            if svc_tokens >= svc_limit:
                exceeded_reason = (
                    f"Dịch vụ '{svc_name}' đã đạt hạn mức riêng {svc_limit:,} tokens trong tháng này."
                )

    if exceeded_reason and quota.enforcement_mode == QuotaEnforcementMode.HARD_BLOCK.value:
        return False, exceeded_reason, meta

    return True, exceeded_reason, meta


async def record_usage(
    *,
    company_id: uuid.UUID,
    service_id: uuid.UUID | None,
    agent_id: uuid.UUID | None,
    operation_type: str,
    llm_provider: str,
    model_name: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency_ms: float = 0.0,
    is_estimated: bool = False,
    status: str = "success",
) -> None:
    """
    Persist a UsageLog entry in an isolated async session so usage telemetry
    never disrupts or rolls back primary chat/ingestion transactions.
    """
    try:
        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(completion_tokens or 0))
        total_tok = p_tok + c_tok
        cost_usd = calculate_cost_usd(model_name, p_tok, c_tok)

        async with async_session_factory() as s_db:
            log = UsageLog(
                company_id=company_id,
                service_id=service_id,
                agent_id=agent_id,
                operation_type=operation_type,
                llm_provider=(llm_provider or "google").lower().strip(),
                model_name=(model_name or "unknown").strip(),
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=total_tok,
                estimated_cost_usd=cost_usd,
                latency_ms=round(float(latency_ms or 0.0), 2),
                is_estimated=bool(is_estimated),
                status=status,
            )
            s_db.add(log)
            await s_db.commit()
    except Exception as exc:
        print(f"[USAGE_LOG_ERROR] Failed to persist usage log: {exc}")
