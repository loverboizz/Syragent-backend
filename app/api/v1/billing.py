"""
Tier Subscription & PayOS VietQR Billing Endpoints.

Handles:
  - GET  /api/v1/billing/plans                              : Public Tier catalog & VND pricing
  - GET  /api/v1/billing/subscription                       : Current company subscription & quota snapshot
  - POST /api/v1/billing/checkout                           : Create server-priced PayOS VietQR order
  - GET  /api/v1/billing/orders                             : Paginated payment & invoice history
  - POST /api/v1/billing/orders/{order_code}/sync           : Reconcile order status with PayOS API
  - POST /api/v1/billing/orders/{order_code}/cancel         : Cancel a PENDING payment order
  - POST /api/v1/billing/downgrade                          : Schedule or apply downgrade to STARTER
  - POST /api/v1/billing/webhooks/payos                     : PayOS HMAC-SHA256 webhook receiver
  - POST /api/v1/billing/orders/{order_code}/simulate-paid  : Local dev-only Sandbox confirmation
"""

from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import require_permissions
from app.core.permissions import PermissionCode
from app.core.plans import PLANS_CATALOG, get_plan, normalize_plan_code
from app.models.billing import PaymentOrder, PaymentOrderStatus
from app.models.usage import UsageLog
from app.models.user import User
from app.schemas.billing import (
    CheckoutRequest,
    DowngradeRequest,
    PaymentOrderListResponse,
    PaymentOrderResponse,
    PlanItemResponse,
    SubscriptionResponse,
)
from app.services import billing_service, payos_client
from app.services.usage_service import get_month_start_utc, get_or_create_company_quota

router = APIRouter(prefix="/billing", tags=["Billing & Tier Subscriptions"])


def _serialize_order(order: PaymentOrder) -> PaymentOrderResponse:
    plan = get_plan(normalize_plan_code(order.plan_code))
    return PaymentOrderResponse(
        id=order.id,
        company_id=order.company_id,
        order_code=order.order_code,
        order_type=order.order_type,
        plan_code=order.plan_code,
        plan_name=plan.name,
        billing_cycle=order.billing_cycle,
        amount_vnd=order.amount_vnd,
        currency=order.currency,
        status=order.status,
        provider=order.provider,
        provider_payment_link_id=order.provider_payment_link_id,
        checkout_url=order.checkout_url,
        qr_code=order.qr_code,
        provider_reference=order.provider_reference,
        description=order.description,
        expires_at=order.expires_at,
        paid_at=order.paid_at,
        created_at=order.created_at,
    )


async def _build_subscription_response(
    db: AsyncSession,
    company_id: Any,
) -> SubscriptionResponse:
    sub = await billing_service.get_or_create_subscription(db, company_id)
    plan = get_plan(normalize_plan_code(sub.plan_code))
    quota = await get_or_create_company_quota(db, company_id)

    month_start = get_month_start_utc()
    usage_stmt = select(
        func.coalesce(func.sum(UsageLog.total_tokens), 0),
        func.count(UsageLog.id),
    ).where(
        UsageLog.company_id == company_id,
        UsageLog.created_at >= month_start,
        UsageLog.status != "quota_exceeded",
    )
    month_tokens, month_requests = (await db.execute(usage_stmt)).one()
    month_tokens = int(month_tokens or 0)
    month_requests = int(month_requests or 0)

    token_pct = (
        round((month_tokens / quota.monthly_token_limit) * 100, 2)
        if quota.monthly_token_limit > 0
        else 0.0
    )
    request_pct = (
        round((month_requests / quota.monthly_request_limit) * 100, 2)
        if quota.monthly_request_limit > 0
        else 0.0
    )

    days_remaining: int | None = None
    if sub.current_period_end is not None:
        delta = sub.current_period_end - datetime.now(timezone.utc)
        days_remaining = max(0, int((delta.total_seconds() + 86399) // 86400))

    return SubscriptionResponse(
        company_id=sub.company_id,
        plan_code=plan.code.value,
        plan_name=plan.name,
        billing_cycle=sub.billing_cycle,
        status=sub.status,
        current_period_start=sub.current_period_start,
        current_period_end=sub.current_period_end,
        days_remaining=days_remaining,
        pending_plan_code=sub.pending_plan_code,
        pending_billing_cycle=sub.pending_billing_cycle,
        monthly_token_limit=quota.monthly_token_limit,
        monthly_request_limit=quota.monthly_request_limit,
        month_tokens_used=month_tokens,
        month_requests_used=month_requests,
        token_usage_pct=token_pct,
        request_usage_pct=request_pct,
        enforcement_mode=quota.enforcement_mode,
        payos_configured=settings.payos_configured,
        sandbox_mode=(not settings.payos_configured and settings.is_development),
        demo_amount_override=settings.PAYOS_DEMO_AMOUNT_OVERRIDE if settings.PAYOS_DEMO_AMOUNT_OVERRIDE >= 2000 else 0,
    )


@router.get(
    "/plans",
    response_model=list[PlanItemResponse],
    summary="List public Syragent subscription tiers & VND pricing",
)
async def list_plans():
    """Return the public tier catalog for Landing Page pricing and Dashboard Billing tab."""
    return [
        PlanItemResponse(
            code=p.code.value,
            name=p.name,
            tagline=p.tagline,
            badge=p.badge,
            rank=p.rank,
            price_monthly_vnd=p.price_monthly_vnd,
            price_yearly_vnd=p.price_yearly_vnd,
            yearly_discount_pct=p.yearly_discount_pct,
            monthly_token_limit=p.monthly_token_limit,
            monthly_request_limit=p.monthly_request_limit,
            features=list(p.features),
            is_popular=p.is_popular,
        )
        for p in PLANS_CATALOG
    ]


@router.get(
    "/subscription",
    response_model=SubscriptionResponse,
    summary="Get active company subscription and synchronized quota usage",
)
async def get_subscription(
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.BILLING_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    return await _build_subscription_response(db, current_user.company_id)


@router.post(
    "/checkout",
    response_model=PaymentOrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a PayOS VietQR checkout order for tier upgrade or renewal",
)
async def create_checkout(
    payload: CheckoutRequest,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.BILLING_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        order = await billing_service.create_checkout_order(
            db,
            company_id=current_user.company_id,
            user=current_user,
            plan_code=payload.plan_code,
            billing_cycle=payload.billing_cycle,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except payos_client.PayOSError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    return _serialize_order(order)


@router.get(
    "/orders",
    response_model=PaymentOrderListResponse,
    summary="List company payment orders and invoice history",
)
async def list_orders(
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.BILLING_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    items, total = await billing_service.list_payment_orders(
        db,
        company_id=current_user.company_id,
        limit=limit,
        offset=offset,
    )
    return PaymentOrderListResponse(
        items=[_serialize_order(o) for o in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/orders/{order_code}/sync",
    response_model=PaymentOrderResponse,
    summary="Synchronize a payment order status directly with PayOS",
)
async def sync_order(
    order_code: int,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.BILLING_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        order = await billing_service.sync_order_with_payos(
            db,
            company_id=current_user.company_id,
            order_code=order_code,
        )
    except payos_client.PayOSError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Không tìm thấy đơn hàng.")
    return _serialize_order(order)


@router.post(
    "/orders/{order_code}/cancel",
    response_model=PaymentOrderResponse,
    summary="Cancel a pending PayOS checkout order",
)
async def cancel_order(
    order_code: int,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.BILLING_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    order = await billing_service.cancel_pending_order(
        db,
        company_id=current_user.company_id,
        order_code=order_code,
    )
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Không tìm thấy đơn hàng.")
    return _serialize_order(order)


@router.post(
    "/downgrade",
    response_model=SubscriptionResponse,
    summary="Schedule or immediately downgrade subscription to STARTER",
)
async def downgrade_plan(
    payload: DowngradeRequest,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.BILLING_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        await billing_service.downgrade_subscription(
            db,
            company_id=current_user.company_id,
            target_plan_code=payload.target_plan_code,
            immediate=payload.immediate,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return await _build_subscription_response(db, current_user.company_id)


@router.post(
    "/orders/{order_code}/simulate-paid",
    response_model=PaymentOrderResponse,
    summary="[Dev Sandbox Only] Simulate a verified payment when PayOS keys are absent locally",
)
async def simulate_sandbox_paid(
    order_code: int,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.BILLING_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    if not settings.is_development:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tính năng giả lập thanh toán chỉ khả dụng ở môi trường phát triển (development).",
        )

    res = await db.execute(
        select(PaymentOrder).where(
            PaymentOrder.company_id == current_user.company_id,
            PaymentOrder.order_code == order_code,
        )
    )
    existing = res.scalar_one_or_none()
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Không tìm thấy đơn hàng.")
    if existing.provider != "SANDBOX":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Chỉ được giả lập cho đơn hàng ở chế độ Dev Sandbox.",
        )
    if existing.status != PaymentOrderStatus.PENDING.value:
        return _serialize_order(existing)

    updated, _ = await billing_service.activate_paid_order(
        db,
        order_code=order_code,
        paid_amount=existing.amount_vnd,
        provider_reference=f"SANDBOX_TX_{order_code}",
        webhook_payload={"source": "dev_sandbox_simulate", "orderCode": order_code},
    )
    return _serialize_order(updated)


@router.post(
    "/webhooks/payos",
    summary="PayOS payment webhook receiver (HMAC-SHA256 verified, idempotent)",
)
async def payos_webhook(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Receive automated transfer confirmations from PayOS:
      1. Verify HMAC-SHA256 signature with `PAYOS_CHECKSUM_KEY`.
      2. Accept PayOS's official webhook URL verification ping (`orderCode == 123`).
      3. Idempotently activate paid orders and synchronize `CompanyQuota`.
    """
    if not settings.PAYOS_CHECKSUM_KEY:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="PAYOS_CHECKSUM_KEY chưa được cấu hình.",
        )

    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payload webhook không phải JSON hợp lệ.",
        ) from exc

    if not isinstance(body, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payload webhook không hợp lệ.",
        )

    data = body.get("data")
    signature = body.get("signature")
    if not payos_client.verify_webhook_signature(data, signature, settings.PAYOS_CHECKSUM_KEY):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Chữ ký webhook PayOS không hợp lệ.",
        )

    # PayOS sends a test transaction with orderCode=123 when registering/confirming a webhook URL
    raw_order_code = data.get("orderCode") if isinstance(data, dict) else None
    try:
        order_code = int(raw_order_code)
    except (TypeError, ValueError):
        return {"success": True, "ignored": True, "reason": "invalid_order_code"}

    if order_code == 123 or str(data.get("description", "")).lower().startswith("ma giao dich thu nghiem"):
        return {"success": True, "verified_ping": True}

    is_success = bool(body.get("success", True)) and str(body.get("code", data.get("code", ""))) == "00"
    if not is_success:
        return {"success": True, "ignored": True, "reason": "non_success_code"}

    raw_amount = data.get("amount")
    paid_amount = int(raw_amount) if raw_amount is not None else None
    reference = data.get("reference") or data.get("paymentLinkId")

    try:
        order, newly_activated = await billing_service.activate_paid_order(
            db,
            order_code=order_code,
            paid_amount=paid_amount,
            provider_reference=str(reference) if reference else None,
            webhook_payload=body,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if order is None:
        return {"success": True, "ignored": True, "reason": "order_not_found"}

    return {
        "success": True,
        "order_code": order.order_code,
        "status": order.status,
        "newly_activated": newly_activated,
    }
