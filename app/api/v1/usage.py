"""
Usage Analytics, Metering Logs & Quota Control Endpoints.

Handles:
  - GET   /api/v1/usage/summary    : KPI overview & current-month quota progress
  - GET   /api/v1/usage/timeseries : Daily token/request/cost timeline
  - GET   /api/v1/usage/breakdown  : Breakdown by LLM model and by Service
  - GET   /api/v1/usage/logs       : Paginated raw usage audit logs
  - GET   /api/v1/usage/quota      : Tenant + per-service quota configuration
  - PATCH /api/v1/usage/quota      : Update tenant + per-service quota guardrails
  - GET   /api/v1/usage/export     : Export usage logs as UTF-8 CSV report
"""

import csv
import io
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import (
    apply_service_scope_filter,
    require_permissions,
    user_can_access_service,
    verify_service_access,
)
from app.core.permissions import PermissionCode
from app.models.service import Service
from app.models.usage import UsageLog
from app.models.user import User
from app.schemas.usage import (
    QuotaConfigResponse,
    QuotaConfigUpdate,
    ServiceQuotaItem,
    UsageBreakdownResponse,
    UsageLogItemResponse,
    UsageLogsPageResponse,
    UsageModelBreakdownItem,
    UsageServiceBreakdownItem,
    UsageSummaryResponse,
    UsageTimeseriesPoint,
)
from app.services.usage_service import (
    USD_TO_VND_RATE,
    get_month_start_utc,
    get_or_create_company_quota,
)

router = APIRouter(prefix="/usage", tags=["Usage & Quotas"])


def _apply_usage_filters(stmt, current_user: User, service_id: uuid.UUID | None = None):
    """Apply tenant isolation, RBAC service scope, and optional service_id filter."""
    stmt = stmt.where(UsageLog.company_id == current_user.company_id)
    stmt = apply_service_scope_filter(stmt, current_user, UsageLog.service_id)
    if service_id is not None:
        if not user_can_access_service(current_user, service_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn không được phân quyền xem thống kê của dịch vụ này.",
            )
        stmt = stmt.where(UsageLog.service_id == service_id)
    return stmt


async def _build_quota_response(db: AsyncSession, current_user: User) -> QuotaConfigResponse:
    """Assemble current company quota + month-to-date totals + accessible per-service quotas."""
    quota = await get_or_create_company_quota(db, current_user.company_id)
    month_start = get_month_start_utc()

    comp_stmt = select(
        func.coalesce(func.sum(UsageLog.total_tokens), 0),
        func.count(UsageLog.id),
    ).where(
        UsageLog.company_id == current_user.company_id,
        UsageLog.created_at >= month_start,
        UsageLog.status != "quota_exceeded",
    )
    month_tokens, month_requests = (await db.execute(comp_stmt)).one()

    svc_stmt = (
        select(Service)
        .where(Service.company_id == current_user.company_id)
        .order_by(Service.created_at.desc())
    )
    svc_stmt = apply_service_scope_filter(svc_stmt, current_user, Service.id)
    services = list((await db.execute(svc_stmt)).scalars().all())

    # Fetch month-to-date token usage per service
    svc_usage_stmt = (
        select(
            UsageLog.service_id,
            func.coalesce(func.sum(UsageLog.total_tokens), 0),
        )
        .where(
            UsageLog.company_id == current_user.company_id,
            UsageLog.created_at >= month_start,
            UsageLog.status != "quota_exceeded",
            UsageLog.service_id.is_not(None),
        )
        .group_by(UsageLog.service_id)
    )
    svc_usage_map = {
        row[0]: int(row[1] or 0)
        for row in (await db.execute(svc_usage_stmt)).all()
    }

    service_quotas = [
        ServiceQuotaItem(
            service_id=s.id,
            service_name=s.name,
            service_code=s.code,
            monthly_token_limit=s.monthly_token_limit,
            month_tokens_used=svc_usage_map.get(s.id, 0),
        )
        for s in services
    ]

    return QuotaConfigResponse(
        company_id=current_user.company_id,
        plan_name=quota.plan_name,
        monthly_token_limit=int(quota.monthly_token_limit),
        monthly_request_limit=int(quota.monthly_request_limit),
        warning_threshold_pct=int(quota.warning_threshold_pct),
        enforcement_mode=quota.enforcement_mode,
        month_tokens_used=int(month_tokens or 0),
        month_requests_used=int(month_requests or 0),
        updated_at=quota.updated_at,
        service_quotas=service_quotas,
    )


@router.get(
    "/summary",
    response_model=UsageSummaryResponse,
    summary="Get Usage KPI summary and monthly quota progress",
)
async def get_usage_summary(
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.USAGE_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
    days: int = Query(default=30, ge=1, le=365),
    service_id: uuid.UUID | None = Query(default=None),
):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    month_start = get_month_start_utc(now)

    agg_stmt = select(
        func.coalesce(func.sum(UsageLog.total_tokens), 0),
        func.coalesce(func.sum(UsageLog.prompt_tokens), 0),
        func.coalesce(func.sum(UsageLog.completion_tokens), 0),
        func.count(UsageLog.id),
        func.coalesce(func.sum(case((UsageLog.status == "success", 1), else_=0)), 0),
        func.coalesce(func.sum(case((UsageLog.status == "error", 1), else_=0)), 0),
        func.coalesce(func.sum(case((UsageLog.status == "quota_exceeded", 1), else_=0)), 0),
        func.coalesce(func.sum(UsageLog.estimated_cost_usd), 0),
        func.coalesce(
            func.avg(case((UsageLog.status != "quota_exceeded", UsageLog.latency_ms), else_=None)),
            0.0,
        ),
    ).where(UsageLog.created_at >= cutoff)
    agg_stmt = _apply_usage_filters(agg_stmt, current_user, service_id)

    (
        total_tokens,
        prompt_tokens,
        completion_tokens,
        total_requests,
        successful_requests,
        failed_requests,
        blocked_requests,
        total_cost_usd,
        avg_latency_ms,
    ) = (await db.execute(agg_stmt)).one()

    cost_usd_f = round(float(total_cost_usd or 0), 6)
    cost_vnd = int(round(cost_usd_f * USD_TO_VND_RATE))

    # Current calendar month company quota status
    quota = await get_or_create_company_quota(db, current_user.company_id)
    month_stmt = select(
        func.coalesce(func.sum(UsageLog.total_tokens), 0),
        func.count(UsageLog.id),
    ).where(
        UsageLog.company_id == current_user.company_id,
        UsageLog.created_at >= month_start,
        UsageLog.status != "quota_exceeded",
    )
    month_tokens_used, month_requests_used = (await db.execute(month_stmt)).one()
    month_tokens_used = int(month_tokens_used or 0)
    month_requests_used = int(month_requests_used or 0)

    token_pct = (
        round((month_tokens_used / quota.monthly_token_limit) * 100, 2)
        if quota.monthly_token_limit > 0
        else 0.0
    )
    req_pct = (
        round((month_requests_used / quota.monthly_request_limit) * 100, 2)
        if quota.monthly_request_limit > 0
        else 0.0
    )
    max_pct = max(token_pct, req_pct)
    if max_pct >= 100.0:
        quota_status = "EXCEEDED"
    elif max_pct >= float(quota.warning_threshold_pct):
        quota_status = "WARNING"
    else:
        quota_status = "OK"

    return UsageSummaryResponse(
        days=days,
        total_tokens=int(total_tokens or 0),
        prompt_tokens=int(prompt_tokens or 0),
        completion_tokens=int(completion_tokens or 0),
        total_requests=int(total_requests or 0),
        successful_requests=int(successful_requests or 0),
        failed_requests=int(failed_requests or 0),
        blocked_requests=int(blocked_requests or 0),
        estimated_cost_usd=cost_usd_f,
        estimated_cost_vnd=cost_vnd,
        avg_latency_ms=round(float(avg_latency_ms or 0.0), 1),
        month_tokens_used=month_tokens_used,
        month_requests_used=month_requests_used,
        monthly_token_limit=int(quota.monthly_token_limit),
        monthly_request_limit=int(quota.monthly_request_limit),
        token_usage_pct=token_pct,
        request_usage_pct=req_pct,
        warning_threshold_pct=int(quota.warning_threshold_pct),
        plan_name=quota.plan_name,
        enforcement_mode=quota.enforcement_mode,
        quota_status=quota_status,
    )


@router.get(
    "/timeseries",
    response_model=list[UsageTimeseriesPoint],
    summary="Get daily token, request, and cost time-series",
)
async def get_usage_timeseries(
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.USAGE_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
    days: int = Query(default=30, ge=1, le=365),
    service_id: uuid.UUID | None = Query(default=None),
):
    today_utc = datetime.now(timezone.utc).date()
    start_date = today_utc - timedelta(days=days - 1)
    cutoff = datetime(start_date.year, start_date.month, start_date.day, tzinfo=timezone.utc)

    day_bucket = func.date_trunc("day", UsageLog.created_at)
    stmt = (
        select(
            day_bucket.label("bucket"),
            func.coalesce(func.sum(UsageLog.prompt_tokens), 0),
            func.coalesce(func.sum(UsageLog.completion_tokens), 0),
            func.coalesce(func.sum(UsageLog.total_tokens), 0),
            func.count(UsageLog.id),
            func.coalesce(func.sum(UsageLog.estimated_cost_usd), 0),
        )
        .where(UsageLog.created_at >= cutoff)
        .group_by(day_bucket)
        .order_by(day_bucket.asc())
    )
    stmt = _apply_usage_filters(stmt, current_user, service_id)

    rows = (await db.execute(stmt)).all()
    by_day: dict[str, UsageTimeseriesPoint] = {}
    for bucket, p_tok, c_tok, t_tok, reqs, cost_usd in rows:
        day_str = bucket.date().isoformat() if hasattr(bucket, "date") else str(bucket)[:10]
        by_day[day_str] = UsageTimeseriesPoint(
            date=day_str,
            prompt_tokens=int(p_tok or 0),
            completion_tokens=int(c_tok or 0),
            total_tokens=int(t_tok or 0),
            requests=int(reqs or 0),
            estimated_cost_usd=round(float(cost_usd or 0), 6),
        )

    # Zero-fill missing days for continuous chart rendering
    series: list[UsageTimeseriesPoint] = []
    for offset in range(days):
        d_str = (start_date + timedelta(days=offset)).isoformat()
        series.append(
            by_day.get(
                d_str,
                UsageTimeseriesPoint(
                    date=d_str,
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    requests=0,
                    estimated_cost_usd=0.0,
                ),
            )
        )
    return series


@router.get(
    "/breakdown",
    response_model=UsageBreakdownResponse,
    summary="Get usage breakdown by LLM Model and by Service",
)
async def get_usage_breakdown(
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.USAGE_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
    days: int = Query(default=30, ge=1, le=365),
):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    month_start = get_month_start_utc(now)

    # 1. Breakdown by Model
    model_stmt = (
        select(
            UsageLog.model_name,
            UsageLog.llm_provider,
            func.count(UsageLog.id),
            func.coalesce(func.sum(UsageLog.prompt_tokens), 0),
            func.coalesce(func.sum(UsageLog.completion_tokens), 0),
            func.coalesce(func.sum(UsageLog.total_tokens), 0),
            func.coalesce(func.sum(UsageLog.estimated_cost_usd), 0),
            func.coalesce(func.avg(UsageLog.latency_ms), 0.0),
        )
        .where(UsageLog.created_at >= cutoff)
        .group_by(UsageLog.model_name, UsageLog.llm_provider)
        .order_by(func.sum(UsageLog.total_tokens).desc())
    )
    model_stmt = _apply_usage_filters(model_stmt, current_user)
    model_rows = (await db.execute(model_stmt)).all()
    grand_tokens = sum(int(r[5] or 0) for r in model_rows)

    by_model = [
        UsageModelBreakdownItem(
            model_name=r[0],
            llm_provider=r[1],
            requests=int(r[2] or 0),
            prompt_tokens=int(r[3] or 0),
            completion_tokens=int(r[4] or 0),
            total_tokens=int(r[5] or 0),
            estimated_cost_usd=round(float(r[6] or 0), 6),
            avg_latency_ms=round(float(r[7] or 0.0), 1),
            share_pct=round((int(r[5] or 0) / grand_tokens) * 100, 1) if grand_tokens > 0 else 0.0,
        )
        for r in model_rows
    ]

    # 2. Breakdown by Service (period + month-to-date for quota comparison)
    svc_stmt = (
        select(
            UsageLog.service_id,
            func.count(UsageLog.id),
            func.coalesce(func.sum(UsageLog.total_tokens), 0),
            func.coalesce(func.sum(UsageLog.estimated_cost_usd), 0),
        )
        .where(UsageLog.created_at >= cutoff)
        .group_by(UsageLog.service_id)
        .order_by(func.sum(UsageLog.total_tokens).desc())
    )
    svc_stmt = _apply_usage_filters(svc_stmt, current_user)
    svc_rows = (await db.execute(svc_stmt)).all()

    # Load service metadata for accessible services
    accessible_svcs_stmt = select(Service).where(Service.company_id == current_user.company_id)
    accessible_svcs_stmt = apply_service_scope_filter(accessible_svcs_stmt, current_user, Service.id)
    svcs_by_id = {s.id: s for s in (await db.execute(accessible_svcs_stmt)).scalars().all()}

    # Month-to-date tokens per service
    month_svc_stmt = (
        select(
            UsageLog.service_id,
            func.coalesce(func.sum(UsageLog.total_tokens), 0),
        )
        .where(
            UsageLog.created_at >= month_start,
            UsageLog.status != "quota_exceeded",
        )
        .group_by(UsageLog.service_id)
    )
    month_svc_stmt = _apply_usage_filters(month_svc_stmt, current_user)
    month_by_svc = {r[0]: int(r[1] or 0) for r in (await db.execute(month_svc_stmt)).all()}

    svc_total_tokens = sum(int(r[2] or 0) for r in svc_rows)
    by_service: list[UsageServiceBreakdownItem] = []
    for svc_id, reqs, t_tok, cost_usd in svc_rows:
        svc_obj = svcs_by_id.get(svc_id) if svc_id else None
        t_tok_int = int(t_tok or 0)
        by_service.append(
            UsageServiceBreakdownItem(
                service_id=svc_id,
                service_name=svc_obj.name if svc_obj else "Dịch vụ đã xóa",
                service_code=svc_obj.code if svc_obj else None,
                requests=int(reqs or 0),
                total_tokens=t_tok_int,
                estimated_cost_usd=round(float(cost_usd or 0), 6),
                monthly_token_limit=svc_obj.monthly_token_limit if svc_obj else None,
                month_tokens_used=month_by_svc.get(svc_id, 0),
                share_pct=round((t_tok_int / svc_total_tokens) * 100, 1) if svc_total_tokens > 0 else 0.0,
            )
        )

    return UsageBreakdownResponse(days=days, by_model=by_model, by_service=by_service)


@router.get(
    "/logs",
    response_model=UsageLogsPageResponse,
    summary="List paginated AI usage audit logs",
)
async def list_usage_logs(
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.USAGE_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=25, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    service_id: uuid.UUID | None = Query(default=None),
    model: str | None = Query(default=None),
    operation: str | None = Query(default=None),
    log_status: str | None = Query(default=None, alias="status"),
):
    count_stmt = select(func.count(UsageLog.id))
    count_stmt = _apply_usage_filters(count_stmt, current_user, service_id)

    data_stmt = (
        select(UsageLog, Service.name)
        .outerjoin(Service, UsageLog.service_id == Service.id)
    )
    data_stmt = _apply_usage_filters(data_stmt, current_user, service_id)

    if model:
        count_stmt = count_stmt.where(UsageLog.model_name == model)
        data_stmt = data_stmt.where(UsageLog.model_name == model)
    if operation:
        count_stmt = count_stmt.where(UsageLog.operation_type == operation)
        data_stmt = data_stmt.where(UsageLog.operation_type == operation)
    if log_status:
        count_stmt = count_stmt.where(UsageLog.status == log_status)
        data_stmt = data_stmt.where(UsageLog.status == log_status)

    total = int((await db.execute(count_stmt)).scalar() or 0)
    rows = (
        await db.execute(
            data_stmt.order_by(UsageLog.created_at.desc()).offset(offset).limit(limit)
        )
    ).all()

    items = [
        UsageLogItemResponse(
            id=log.id,
            service_id=log.service_id,
            service_name=svc_name or "—",
            agent_id=log.agent_id,
            operation_type=log.operation_type,
            llm_provider=log.llm_provider,
            model_name=log.model_name,
            prompt_tokens=log.prompt_tokens,
            completion_tokens=log.completion_tokens,
            total_tokens=log.total_tokens,
            estimated_cost_usd=round(float(log.estimated_cost_usd or 0), 6),
            latency_ms=round(float(log.latency_ms or 0), 1),
            is_estimated=bool(log.is_estimated),
            status=log.status,
            created_at=log.created_at,
        )
        for log, svc_name in rows
    ]

    return UsageLogsPageResponse(total=total, limit=limit, offset=offset, items=items)


@router.get(
    "/quota",
    response_model=QuotaConfigResponse,
    summary="Get tenant and per-service monthly AI quota configuration",
)
async def get_quota_config(
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.USAGE_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    return await _build_quota_response(db, current_user)


@router.patch(
    "/quota",
    response_model=QuotaConfigResponse,
    summary="Update tenant and per-service monthly AI quota limits & enforcement mode",
)
async def update_quota_config(
    payload: QuotaConfigUpdate,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.USAGE_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    has_company_fields = any(
        val is not None
        for val in (
            payload.plan_name,
            payload.monthly_token_limit,
            payload.monthly_request_limit,
            payload.warning_threshold_pct,
            payload.enforcement_mode,
        )
    )

    if has_company_fields and current_user.allowed_service_ids is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Chỉ quản trị viên toàn công ty (ALL scope) mới được thay đổi hạn mức cấp doanh nghiệp.",
        )

    quota = await get_or_create_company_quota(db, current_user.company_id)

    if payload.plan_name is not None:
        quota.plan_name = payload.plan_name
    if payload.monthly_token_limit is not None:
        quota.monthly_token_limit = payload.monthly_token_limit
    if payload.monthly_request_limit is not None:
        quota.monthly_request_limit = payload.monthly_request_limit
    if payload.warning_threshold_pct is not None:
        quota.warning_threshold_pct = payload.warning_threshold_pct
    if payload.enforcement_mode is not None:
        quota.enforcement_mode = payload.enforcement_mode.value

    if payload.service_quotas:
        for item in payload.service_quotas:
            svc = await verify_service_access(item.service_id, current_user, db)
            svc.monthly_token_limit = item.monthly_token_limit

    await db.flush()
    return await _build_quota_response(db, current_user)


def _csv_safe(value: Any) -> Any:
    """Neutralize spreadsheet formula injection (DDE) in exported CSV text cells."""
    if not isinstance(value, str) or not value:
        return value
    if value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{value}"
    return value


@router.get(
    "/export",
    summary="Export usage logs as UTF-8 CSV file",
)
async def export_usage_csv(
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.USAGE_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
    days: int = Query(default=30, ge=1, le=365),
    service_id: uuid.UUID | None = Query(default=None),
):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    stmt = (
        select(UsageLog, Service.name)
        .outerjoin(Service, UsageLog.service_id == Service.id)
        .where(UsageLog.created_at >= cutoff)
        .order_by(UsageLog.created_at.desc())
        .limit(10_000)
    )
    stmt = _apply_usage_filters(stmt, current_user, service_id)
    rows = (await db.execute(stmt)).all()

    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM for clean Vietnamese display in Excel
    writer = csv.writer(buf)
    writer.writerow([
        "Timestamp (UTC)",
        "Service",
        "Operation",
        "Provider",
        "Model",
        "Prompt Tokens",
        "Completion Tokens",
        "Total Tokens",
        "Estimated Cost (USD)",
        "Estimated Cost (VND)",
        "Latency (ms)",
        "Token Source",
        "Status",
    ])
    for log, svc_name in rows:
        cost_usd = round(float(log.estimated_cost_usd or 0), 6)
        writer.writerow([
            log.created_at.isoformat() if log.created_at else "",
            _csv_safe(svc_name or "—"),
            _csv_safe(log.operation_type),
            _csv_safe(log.llm_provider),
            _csv_safe(log.model_name),
            log.prompt_tokens,
            log.completion_tokens,
            log.total_tokens,
            f"{cost_usd:.6f}",
            int(round(cost_usd * USD_TO_VND_RATE)),
            round(float(log.latency_ms or 0), 1),
            "estimated" if log.is_estimated else "provider",
            _csv_safe(log.status),
        ])

    buf.seek(0)
    filename = f"syragent_usage_{days}d.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
