"""
Subscription & PayOS Billing Business Logic Service.

Handles:
  - Auto-provisioning & lazy expiration of CompanySubscription
  - Automatic synchronization of `CompanyQuota` token & request limits with active Tier
  - Server-side priced PayOS VietQR checkout creation (with Dev Sandbox fallback)
  - Idempotent PAID order activation (`SELECT ... FOR UPDATE`)
  - Direct PayOS status sync, pending order cancellation, and downgrade scheduling
"""

import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.plans import (
    BillingCycle,
    PlanCode,
    compute_plan_price_vnd,
    get_cycle_days,
    get_plan,
    normalize_plan_code,
)
from app.models.billing import (
    CompanySubscription,
    PaymentOrder,
    PaymentOrderStatus,
    PaymentOrderType,
    SubscriptionStatus,
)
from app.models.user import User
from app.services import payos_client
from app.services.usage_service import get_or_create_company_quota

ORDER_EXPIRY_MINUTES = 15


def generate_order_code() -> int:
    """
    Generate a unique positive integer <= 9007199254740991 (JS safe integer) for PayOS.
    Format: <unix_seconds (10 digits)><random 4 digits> -> 14 digits (~1.7e13 << 9e15).
    """
    ts_sec = int(time.time())
    suffix = secrets.randbelow(9000) + 1000
    return ts_sec * 10_000 + suffix


async def sync_quota_with_plan(
    db: AsyncSession,
    company_id: uuid.UUID,
    plan_code: str | PlanCode,
) -> None:
    """Synchronize `company_quotas` monthly token & request limits to match the given plan."""
    plan = get_plan(plan_code)
    quota = await get_or_create_company_quota(db, company_id)
    quota.plan_name = plan.code.value
    quota.monthly_token_limit = plan.monthly_token_limit
    quota.monthly_request_limit = plan.monthly_request_limit
    await db.flush()


async def get_or_create_subscription(
    db: AsyncSession,
    company_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> CompanySubscription:
    """
    Fetch a company's subscription row, auto-creating default STARTER if absent,
    and automatically downgrading expired paid plans back to STARTER.
    """
    res = await db.execute(
        select(CompanySubscription).where(CompanySubscription.company_id == company_id)
    )
    sub = res.scalar_one_or_none()
    if sub is None:
        sub = CompanySubscription(
            company_id=company_id,
            plan_code=PlanCode.STARTER.value,
            billing_cycle=BillingCycle.MONTHLY.value,
            status=SubscriptionStatus.ACTIVE.value,
        )
        try:
            async with db.begin_nested():
                db.add(sub)
                await db.flush()
        except IntegrityError:
            res = await db.execute(
                select(CompanySubscription).where(CompanySubscription.company_id == company_id)
            )
            sub = res.scalar_one()

    await sync_expired_subscription_if_needed(db, sub, now=now)
    return sub


async def sync_expired_subscription_if_needed(
    db: AsyncSession,
    sub: CompanySubscription,
    *,
    now: datetime | None = None,
) -> bool:
    """
    If a paid subscription has passed `current_period_end`, downgrade it to `STARTER`
    and synchronize `CompanyQuota` back to Starter limits. Returns True if downgraded.
    """
    ref_now = now or datetime.now(timezone.utc)
    if (
        sub.plan_code != PlanCode.STARTER.value
        and sub.current_period_end is not None
        and sub.current_period_end <= ref_now
    ):
        sub.plan_code = PlanCode.STARTER.value
        sub.billing_cycle = BillingCycle.MONTHLY.value
        sub.status = SubscriptionStatus.EXPIRED.value
        sub.pending_plan_code = None
        sub.pending_billing_cycle = None
        await db.flush()
        await sync_quota_with_plan(db, sub.company_id, PlanCode.STARTER)
        return True
    return False


async def check_and_sync_company_expiration(
    db: AsyncSession,
    company_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> None:
    """Lightweight expiration check invoked before quota evaluation."""
    res = await db.execute(
        select(CompanySubscription).where(CompanySubscription.company_id == company_id)
    )
    sub = res.scalar_one_or_none()
    if sub is not None:
        await sync_expired_subscription_if_needed(db, sub, now=now)


def _determine_order_type(
    sub: CompanySubscription,
    target_plan: PlanCode,
    target_cycle: BillingCycle,
) -> PaymentOrderType:
    if sub.plan_code == target_plan.value and sub.status == SubscriptionStatus.ACTIVE.value:
        if sub.billing_cycle != target_cycle.value:
            return PaymentOrderType.SWITCH_CYCLE
        return PaymentOrderType.RENEWAL
    return PaymentOrderType.UPGRADE


async def create_checkout_order(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    user: User,
    plan_code: PlanCode,
    billing_cycle: BillingCycle,
) -> PaymentOrder:
    """
    Create a server-priced PayOS VietQR payment order (or Dev Sandbox order when
    running locally without PayOS credentials).
    """
    if plan_code == PlanCode.STARTER:
        raise ValueError("Gói Starter là gói miễn phí. Hãy dùng thao tác Hạ gói thay vì thanh toán.")

    sub = await get_or_create_subscription(db, company_id)
    plan = get_plan(plan_code)
    amount_vnd = compute_plan_price_vnd(
        plan_code,
        billing_cycle,
        demo_amount_override=settings.PAYOS_DEMO_AMOUNT_OVERRIDE,
    )
    order_type = _determine_order_type(sub, plan_code, billing_cycle)

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=ORDER_EXPIRY_MINUTES)
    order_code = generate_order_code()

    cycle_short = "12T" if billing_cycle == BillingCycle.YEARLY else "1T"
    # PayOS bank transfer descriptions max 25 chars (ASCII safe)
    description = f"SYR {plan.code.value} {cycle_short}"[:25]

    frontend_base = (settings.FRONTEND_BASE_URL or "http://localhost:5173").rstrip("/")
    return_url = f"{frontend_base}/services?tab=billing&orderCode={order_code}&status=PAID"
    cancel_url = f"{frontend_base}/services?tab=billing&orderCode={order_code}&status=CANCELLED"

    provider = "PAYOS"
    provider_link_id: str | None = None
    checkout_url: str | None = None
    qr_code: str | None = None

    if settings.payos_configured:
        payos_data = await payos_client.create_payment_link(
            client_id=settings.PAYOS_CLIENT_ID,
            api_key=settings.PAYOS_API_KEY,
            checksum_key=settings.PAYOS_CHECKSUM_KEY,
            order_code=order_code,
            amount=amount_vnd,
            description=description,
            return_url=return_url,
            cancel_url=cancel_url,
            expired_at=int(expires_at.timestamp()),
            items=[
                {
                    "name": f"Syragent {plan.name} ({'Nam' if billing_cycle == BillingCycle.YEARLY else 'Thang'})",
                    "quantity": 1,
                    "price": amount_vnd,
                }
            ],
            buyer_name=user.full_name or user.email,
            buyer_email=user.email,
        )
        provider_link_id = payos_data.get("paymentLinkId")
        checkout_url = payos_data.get("checkoutUrl")
        qr_code = payos_data.get("qrCode")
    elif settings.is_development:
        provider = "SANDBOX"
        provider_link_id = f"sandbox_{order_code}"
        checkout_url = return_url
        qr_code = f"SANDBOX_VIETQR|SYRAGENT|{order_code}|{amount_vnd}|{description}"
    else:
        raise payos_client.PayOSError(
            "Cổng thanh toán PayOS chưa được cấu hình (thiếu PAYOS_CLIENT_ID, PAYOS_API_KEY hoặc PAYOS_CHECKSUM_KEY)."
        )

    order = PaymentOrder(
        company_id=company_id,
        created_by_user_id=user.id,
        order_code=order_code,
        order_type=order_type.value,
        plan_code=plan_code.value,
        billing_cycle=billing_cycle.value,
        amount_vnd=amount_vnd,
        currency="VND",
        status=PaymentOrderStatus.PENDING.value,
        provider=provider,
        provider_payment_link_id=provider_link_id,
        checkout_url=checkout_url,
        qr_code=qr_code,
        description=description,
        expires_at=expires_at,
    )
    db.add(order)
    await db.flush()
    await db.refresh(order)
    return order


async def activate_paid_order(
    db: AsyncSession,
    *,
    order_code: int,
    paid_amount: int | None = None,
    provider_reference: str | None = None,
    webhook_payload: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[PaymentOrder | None, bool]:
    """
    Idempotently transition a PaymentOrder to PAID, extend/activate CompanySubscription,
    and synchronize CompanyQuota.

    Returns (order, newly_activated).
    """
    stmt = (
        select(PaymentOrder)
        .where(PaymentOrder.order_code == int(order_code))
        .with_for_update()
    )
    order = (await db.execute(stmt)).scalar_one_or_none()
    if order is None:
        return None, False

    # Already processed — idempotent no-op
    if order.status == PaymentOrderStatus.PAID.value:
        return order, False

    if paid_amount is not None and int(paid_amount) < int(order.amount_vnd):
        raise ValueError(
            f"Số tiền thanh toán ({paid_amount}) thấp hơn giá trị đơn hàng ({order.amount_vnd})."
        )

    ref_now = now or datetime.now(timezone.utc)
    order.status = PaymentOrderStatus.PAID.value
    order.paid_at = ref_now
    if provider_reference:
        order.provider_reference = str(provider_reference)[:128]
    if webhook_payload is not None:
        order.webhook_payload = webhook_payload

    sub = await get_or_create_subscription(db, order.company_id, now=ref_now)
    cycle_days = get_cycle_days(order.billing_cycle)

    # Stack remaining days when renewing the same active paid plan early
    is_same_active_paid_plan = (
        sub.plan_code == order.plan_code
        and sub.status == SubscriptionStatus.ACTIVE.value
        and sub.current_period_end is not None
        and sub.current_period_end > ref_now
    )
    if is_same_active_paid_plan:
        period_start = sub.current_period_start or ref_now
        period_end = sub.current_period_end + timedelta(days=cycle_days)
    else:
        period_start = ref_now
        period_end = ref_now + timedelta(days=cycle_days)

    sub.plan_code = normalize_plan_code(order.plan_code).value
    sub.billing_cycle = order.billing_cycle
    sub.status = SubscriptionStatus.ACTIVE.value
    sub.current_period_start = period_start
    sub.current_period_end = period_end
    sub.pending_plan_code = None
    sub.pending_billing_cycle = None

    await db.flush()
    await sync_quota_with_plan(db, order.company_id, sub.plan_code)
    await db.refresh(order)
    return order, True


async def sync_order_with_payos(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    order_code: int,
) -> PaymentOrder | None:
    """
    Reconcile a company's order directly against PayOS API (fallback when webhook is delayed
    or during local development without a public webhook tunnel).
    """
    res = await db.execute(
        select(PaymentOrder).where(
            PaymentOrder.company_id == company_id,
            PaymentOrder.order_code == int(order_code),
        )
    )
    order = res.scalar_one_or_none()
    if order is None:
        return None

    if order.status == PaymentOrderStatus.PAID.value:
        return order

    if order.provider == "SANDBOX":
        # Expire stale sandbox pending orders cleanly
        now = datetime.now(timezone.utc)
        if (
            order.status == PaymentOrderStatus.PENDING.value
            and order.expires_at is not None
            and order.expires_at <= now
        ):
            order.status = PaymentOrderStatus.EXPIRED.value
            await db.flush()
            await db.refresh(order)
        return order

    if not settings.payos_configured:
        return order

    info = await payos_client.get_payment_link_info(
        client_id=settings.PAYOS_CLIENT_ID,
        api_key=settings.PAYOS_API_KEY,
        order_code=order.order_code,
    )
    remote_status = str(info.get("status") or "").strip().upper()
    if remote_status == "PAID":
        transactions = info.get("transactions") or []
        first_tx = transactions[0] if isinstance(transactions, list) and transactions else {}
        ref = first_tx.get("reference") if isinstance(first_tx, dict) else None
        paid_amt = info.get("amountPaid") or info.get("amount")
        updated, _ = await activate_paid_order(
            db,
            order_code=order.order_code,
            paid_amount=int(paid_amt) if paid_amt is not None else order.amount_vnd,
            provider_reference=ref,
            webhook_payload={"source": "payos_sync", "data": info},
        )
        return updated

    if remote_status in ("CANCELLED", "EXPIRED"):
        order.status = (
            PaymentOrderStatus.CANCELLED.value
            if remote_status == "CANCELLED"
            else PaymentOrderStatus.EXPIRED.value
        )
        await db.flush()
        await db.refresh(order)
    return order


async def cancel_pending_order(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    order_code: int,
) -> PaymentOrder | None:
    """Cancel a PENDING order both locally and on PayOS (if applicable)."""
    res = await db.execute(
        select(PaymentOrder)
        .where(
            PaymentOrder.company_id == company_id,
            PaymentOrder.order_code == int(order_code),
        )
        .with_for_update()
    )
    order = res.scalar_one_or_none()
    if order is None:
        return None
    if order.status != PaymentOrderStatus.PENDING.value:
        return order

    if order.provider == "PAYOS" and settings.payos_configured:
        try:
            await payos_client.cancel_payment_link(
                client_id=settings.PAYOS_CLIENT_ID,
                api_key=settings.PAYOS_API_KEY,
                order_code=order.order_code,
            )
        except payos_client.PayOSError:
            # Proceed with local cancellation if link was already expired/cancelled remotely
            pass

    order.status = PaymentOrderStatus.CANCELLED.value
    await db.flush()
    await db.refresh(order)
    return order


async def downgrade_subscription(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    target_plan_code: PlanCode = PlanCode.STARTER,
    immediate: bool = False,
) -> CompanySubscription:
    """
    Downgrade a paid subscription to STARTER (immediately or scheduled at period end).
    """
    sub = await get_or_create_subscription(db, company_id)
    if sub.plan_code == PlanCode.STARTER.value:
        return sub

    if target_plan_code != PlanCode.STARTER:
        raise ValueError("Hạ gói trực tiếp hiện chỉ hỗ trợ chuyển về gói miễn phí STARTER.")

    if immediate or sub.current_period_end is None:
        sub.plan_code = PlanCode.STARTER.value
        sub.billing_cycle = BillingCycle.MONTHLY.value
        sub.status = SubscriptionStatus.ACTIVE.value
        sub.current_period_start = None
        sub.current_period_end = None
        sub.pending_plan_code = None
        sub.pending_billing_cycle = None
        await db.flush()
        await sync_quota_with_plan(db, company_id, PlanCode.STARTER)
    else:
        sub.pending_plan_code = PlanCode.STARTER.value
        sub.pending_billing_cycle = BillingCycle.MONTHLY.value
        await db.flush()

    await db.refresh(sub)
    return sub


async def list_payment_orders(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[PaymentOrder], int]:
    """Return paginated payment order history for a company (newest first)."""
    total_stmt = select(func.count(PaymentOrder.id)).where(
        PaymentOrder.company_id == company_id
    )
    total = int((await db.execute(total_stmt)).scalar() or 0)

    items_stmt = (
        select(PaymentOrder)
        .where(PaymentOrder.company_id == company_id)
        .order_by(PaymentOrder.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    items = list((await db.execute(items_stmt)).scalars().all())
    return items, total
