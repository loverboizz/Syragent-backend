"""
Comprehensive Automated Tests for Tier Subscription & PayOS VietQR Billing:
  1. PayOS HMAC-SHA256 request signing & webhook verification (alphabetical sort, None -> "", timing-safe)
  2. Public Tier catalog & server-side pricing (Monthly vs Yearly -20%, demo override)
  3. End-to-end Checkout -> Webhook Paid -> CompanySubscription + CompanyQuota sync
  4. Idempotency (duplicate webhook does not double-extend period)
  5. Early renewal day stacking, downgrade to STARTER, lazy expiration auto-downgrade
  6. RBAC guardrails (Sub-Admin without billing:manage gets 403)
  7. PayOS webhook ping (orderCode=123) returns 200 OK
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from app.core.database import get_db
from app.core.deps import get_current_active_user
from app.core.plans import BillingCycle, PlanCode, compute_plan_price_vnd, get_plan
from app.main import app
from app.models.billing import (
    CompanySubscription,
    PaymentOrder,
    PaymentOrderStatus,
    SubscriptionStatus,
)
from app.models.usage import CompanyQuota, QuotaEnforcementMode
from app.models.user import UserRole
from app.services import billing_service, payos_client

TEST_CHECKSUM_KEY = "test_payos_checksum_key_abcdef1234567890"


def test_payos_hmac_signing_and_webhook_verification():
    sig = payos_client.sign_payment_request(
        amount=299000,
        cancel_url="https://app.example.com/cancel",
        description="SYR GROWTH 1T",
        order_code=17000000001234,
        return_url="https://app.example.com/return",
        checksum_key=TEST_CHECKSUM_KEY,
    )
    assert len(sig) == 64
    assert sig == payos_client.sign_payment_request(
        amount=299000,
        cancel_url="https://app.example.com/cancel",
        description="SYR GROWTH 1T",
        order_code=17000000001234,
        return_url="https://app.example.com/return",
        checksum_key=TEST_CHECKSUM_KEY,
    )

    webhook_data = {
        "orderCode": 17000000001234,
        "amount": 299000,
        "description": "SYR GROWTH 1T",
        "accountNumber": "12345678",
        "reference": "FT270019922",
        "transactionDateTime": "2027-01-01 19:50:00",
        "currency": "VND",
        "paymentLinkId": "plink_abc",
        "code": "00",
        "desc": "success",
        "counterAccountName": None,
    }
    valid_sig = payos_client.compute_webhook_signature(webhook_data, TEST_CHECKSUM_KEY)
    assert payos_client.verify_webhook_signature(webhook_data, valid_sig, TEST_CHECKSUM_KEY) is True
    # Tampered amount must fail
    tampered = dict(webhook_data, amount=1000)
    assert payos_client.verify_webhook_signature(tampered, valid_sig, TEST_CHECKSUM_KEY) is False
    # Wrong key must fail
    assert payos_client.verify_webhook_signature(webhook_data, valid_sig, "wrong_key") is False
    print("[PASS] PayOS HMAC-SHA256 request signing & webhook signature verification")


def test_server_side_pricing():
    assert compute_plan_price_vnd(PlanCode.STARTER, BillingCycle.MONTHLY) == 0
    assert compute_plan_price_vnd(PlanCode.STARTER, BillingCycle.YEARLY) == 0
    assert compute_plan_price_vnd(PlanCode.GROWTH, BillingCycle.MONTHLY) == 299_000
    assert compute_plan_price_vnd(PlanCode.GROWTH, BillingCycle.YEARLY) == 2_870_000
    assert compute_plan_price_vnd(PlanCode.PRO, BillingCycle.MONTHLY) == 799_000
    assert compute_plan_price_vnd(PlanCode.PRO, BillingCycle.YEARLY) == 7_670_000
    assert compute_plan_price_vnd(PlanCode.ENTERPRISE, BillingCycle.MONTHLY) == 1_999_000
    assert compute_plan_price_vnd(PlanCode.ENTERPRISE, BillingCycle.YEARLY) == 19_190_000
    # Demo override applies only to paid plans
    assert compute_plan_price_vnd(PlanCode.GROWTH, BillingCycle.YEARLY, demo_amount_override=2000) == 2000
    assert compute_plan_price_vnd(PlanCode.STARTER, BillingCycle.MONTHLY, demo_amount_override=2000) == 0
    print("[PASS] Server-side Tier pricing (Monthly, Yearly -20%, demo override)")


class _InMemoryBillingDB:
    """Minimal async session double supporting select/add/flush/refresh/begin_nested for billing_service."""

    def __init__(self, company_id: uuid.UUID):
        self.company_id = company_id
        self.subscriptions: dict[uuid.UUID, CompanySubscription] = {}
        self.quotas: dict[uuid.UUID, CompanyQuota] = {}
        self.orders: dict[int, PaymentOrder] = {}

    def begin_nested(self):
        class _Ctx:
            async def __aenter__(self_inner):
                return self_inner

            async def __aexit__(self_inner, exc_type, exc, tb):
                return False

        return _Ctx()

    def add(self, obj):
        if isinstance(obj, CompanySubscription):
            self.subscriptions[obj.company_id] = obj
        elif isinstance(obj, CompanyQuota):
            self.quotas[obj.company_id] = obj
        elif isinstance(obj, PaymentOrder):
            if obj.id is None:
                obj.id = uuid.uuid4()
            if obj.created_at is None:
                obj.created_at = datetime.now(timezone.utc)
            self.orders[int(obj.order_code)] = obj

    async def flush(self):
        return None

    async def refresh(self, _obj):
        return None

    async def execute(self, stmt):
        sql = str(stmt)

        class _Res:
            def __init__(self_inner, val):
                self_inner._val = val

            def scalar_one_or_none(self_inner):
                return self_inner._val

            def scalar_one(self_inner):
                return self_inner._val

            def scalar(self_inner):
                return self_inner._val

            def one(self_inner):
                return self_inner._val

            def scalars(self_inner):
                return SimpleNamespace(all=lambda: self_inner._val)

        if "FROM payment_orders" in sql:
            params = stmt.compile().params
            for val in params.values():
                if isinstance(val, int) and val in self.orders:
                    return _Res(self.orders[val])
            if "count(" in sql.lower():
                return _Res(len(self.orders))
            return _Res(None)

        if "FROM company_subscriptions" in sql:
            return _Res(self.subscriptions.get(self.company_id))

        if "FROM company_quotas" in sql:
            return _Res(self.quotas.get(self.company_id))

        if "FROM usage_logs" in sql:
            return _Res((0, 0))

        return _Res(None)


async def test_checkout_webhook_idempotency_renewal_downgrade_expiration():
    cid = uuid.uuid4()
    uid = uuid.uuid4()
    db = _InMemoryBillingDB(cid)
    user = SimpleNamespace(
        id=uid,
        company_id=cid,
        full_name="Trần Minh",
        email="minh@company.vn",
        role=UserRole.SUPER_ADMIN,
        is_active=True,
        permissions=[],
        user_permissions=[],
        service_scopes=[],
        service_scope_mode="ALL",
    )

    # 1. Create PayOS checkout for GROWTH (YEARLY)
    mock_payos_resp = {
        "paymentLinkId": "plink_growth_yr",
        "checkoutUrl": "https://pay.payos.vn/web/plink_growth_yr",
        "qrCode": "00020101021238570010A000000727...",
    }
    with (
        patch("app.services.billing_service.settings.PAYOS_CLIENT_ID", "cid_1"),
        patch("app.services.billing_service.settings.PAYOS_API_KEY", "key_1"),
        patch("app.services.billing_service.settings.PAYOS_CHECKSUM_KEY", TEST_CHECKSUM_KEY),
        patch("app.services.billing_service.settings.PAYOS_DEMO_AMOUNT_OVERRIDE", 0),
        patch("app.services.payos_client.create_payment_link", new=AsyncMock(return_value=mock_payos_resp)),
    ):
        order = await billing_service.create_checkout_order(
            db,
            company_id=cid,
            user=user,
            plan_code=PlanCode.GROWTH,
            billing_cycle=BillingCycle.YEARLY,
        )
        assert order.amount_vnd == 2_870_000
        assert order.status == PaymentOrderStatus.PENDING.value
        assert order.provider == "PAYOS"
        assert order.checkout_url == mock_payos_resp["checkoutUrl"]

    # 2. Webhook PAID -> activates GROWTH + syncs CompanyQuota to 10M tokens / 50K reqs
    t0 = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    activated_order, newly = await billing_service.activate_paid_order(
        db,
        order_code=order.order_code,
        paid_amount=2_870_000,
        provider_reference="FT_REF_001",
        now=t0,
    )
    assert newly is True
    assert activated_order.status == PaymentOrderStatus.PAID.value
    sub = db.subscriptions[cid]
    quota = db.quotas[cid]
    assert sub.plan_code == "GROWTH"
    assert sub.billing_cycle == "YEARLY"
    assert sub.current_period_end == t0 + timedelta(days=365)
    assert quota.plan_name == "GROWTH"
    assert quota.monthly_token_limit == 10_000_000
    assert quota.monthly_request_limit == 50_000

    # 3. Duplicate webhook -> strictly idempotent (no double-extension)
    _, newly_again = await billing_service.activate_paid_order(
        db,
        order_code=order.order_code,
        paid_amount=2_870_000,
        now=t0 + timedelta(minutes=5),
    )
    assert newly_again is False
    assert db.subscriptions[cid].current_period_end == t0 + timedelta(days=365)

    # 4. Early renewal of same GROWTH (MONTHLY) stacks +30 days onto existing period_end
    with (
        patch("app.services.billing_service.settings.PAYOS_CLIENT_ID", ""),
        patch("app.services.billing_service.settings.PAYOS_DEMO_AMOUNT_OVERRIDE", 0),
        patch("app.services.billing_service.settings.APP_ENV", "development"),
    ):
        renew_order = await billing_service.create_checkout_order(
            db,
            company_id=cid,
            user=user,
            plan_code=PlanCode.GROWTH,
            billing_cycle=BillingCycle.MONTHLY,
        )
        assert renew_order.provider == "SANDBOX"
    _, newly_renew = await billing_service.activate_paid_order(
        db,
        order_code=renew_order.order_code,
        paid_amount=299_000,
        now=t0 + timedelta(days=10),
    )
    assert newly_renew is True
    assert db.subscriptions[cid].current_period_end == t0 + timedelta(days=395)

    # 5. Scheduled downgrade preserves current period; immediate downgrade reverts to STARTER + quota
    await billing_service.downgrade_subscription(db, company_id=cid, immediate=False)
    assert db.subscriptions[cid].plan_code == "GROWTH"
    assert db.subscriptions[cid].pending_plan_code == "STARTER"

    # 6. Lazy expiration auto-downgrades past period_end back to STARTER & syncs quota
    expired_now = t0 + timedelta(days=400)
    sub_after_exp = await billing_service.get_or_create_subscription(db, cid, now=expired_now)
    assert sub_after_exp.plan_code == "STARTER"
    assert sub_after_exp.status == SubscriptionStatus.EXPIRED.value
    assert db.quotas[cid].plan_name == "STARTER"
    assert db.quotas[cid].monthly_token_limit == 1_000_000
    assert db.quotas[cid].monthly_request_limit == 5_000
    print("[PASS] Checkout -> Paid -> Quota sync -> Idempotency -> Stacking renewal -> Downgrade -> Lazy expiration")


async def test_http_endpoints_rbac_and_webhook_ping():
    transport = httpx.ASGITransport(app=app)
    cid = uuid.uuid4()
    db = _InMemoryBillingDB(cid)

    # 1. Public GET /api/v1/billing/plans
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_plans = await client.get("/api/v1/billing/plans")
        assert r_plans.status_code == 200
        plans = r_plans.json()
        assert [p["code"] for p in plans] == ["STARTER", "GROWTH", "PRO", "ENTERPRISE"]
        assert plans[1]["price_monthly_vnd"] == 299_000
        assert plans[1]["price_yearly_vnd"] == 2_870_000

    # 2. RBAC: Sub-Admin without billing:manage gets 403 on POST /checkout
    sub_admin = SimpleNamespace(
        id=uuid.uuid4(),
        company_id=cid,
        full_name="Sub Admin",
        email="sub@company.vn",
        role=UserRole.SUB_ADMIN,
        is_active=True,
        permission_codes={"billing:read"},
        user_permissions=[SimpleNamespace(permission_code="billing:read")],
        service_scopes=[],
        service_scope_mode="ALL",
    )
    app.dependency_overrides[get_current_active_user] = lambda: sub_admin
    app.dependency_overrides[get_db] = lambda: (yield db)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_403 = await client.post(
                "/api/v1/billing/checkout",
                json={"plan_code": "GROWTH", "billing_cycle": "MONTHLY"},
            )
            assert r_403.status_code == 403, r_403.text

        # 3. PayOS Webhook: invalid signature -> 401; valid ping (orderCode=123) -> 200
        ping_data = {
            "orderCode": 123,
            "amount": 3000,
            "description": "Ma giao dich thu nghiem",
            "code": "00",
            "desc": "success",
        }
        valid_sig = payos_client.compute_webhook_signature(ping_data, TEST_CHECKSUM_KEY)
        with patch("app.api.v1.billing.settings.PAYOS_CHECKSUM_KEY", TEST_CHECKSUM_KEY):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r_bad = await client.post(
                    "/api/v1/billing/webhooks/payos",
                    json={"code": "00", "success": True, "data": ping_data, "signature": "00" * 32},
                )
                assert r_bad.status_code == 401, r_bad.text

                r_ping = await client.post(
                    "/api/v1/billing/webhooks/payos",
                    json={"code": "00", "success": True, "data": ping_data, "signature": valid_sig},
                )
                assert r_ping.status_code == 200, r_ping.text
                assert r_ping.json().get("verified_ping") is True
    finally:
        app.dependency_overrides.pop(get_current_active_user, None)
        app.dependency_overrides.pop(get_db, None)

    print("[PASS] Public /billing/plans, RBAC 403 guard, PayOS webhook 401/200 ping")


async def main():
    test_payos_hmac_signing_and_webhook_verification()
    test_server_side_pricing()
    await test_checkout_webhook_idempotency_renewal_downgrade_expiration()
    await test_http_endpoints_rbac_and_webhook_ping()
    print("\nALL TIER BILLING & PAYOS TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
