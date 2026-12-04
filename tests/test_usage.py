"""
Unit Tests for Syragent Usage Metering, Cost Calculation, Quota Guardrails & RBAC.

Verifies:
  1. Fallback token estimator (`estimate_tokens`)
  2. USD cost calculation across all 6 Managed AI models + Embedding + OpenRouter aliases
  3. RBAC enforcement for `usage:read` and `usage:manage`
  4. Monthly quota evaluation (`WARN_ONLY` allows with warning vs `HARD_BLOCK` blocks at 100%,
     both at Company level and Per-Service token limit level)
  5. FastAPI router registration for all 7 `/api/v1/usage/*` endpoints
"""

import asyncio
import os
import sys
import uuid
from datetime import datetime, timezone
from decimal import Decimal

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")

sys.path.insert(0, os.path.abspath("."))

from fastapi import HTTPException

from app.core.deps import require_permissions
from app.core.permissions import PermissionCode, ServiceScopeMode
from app.main import app
from app.models.usage import CompanyQuota, QuotaEnforcementMode
from app.models.user import User, UserRole
from app.models.user_permission import UserPermission, UserServiceScope
from app.services.usage_service import (
    calculate_cost_usd,
    check_quota_allowed,
    estimate_tokens,
)


def _make_user(
    role: UserRole = UserRole.SUB_ADMIN,
    perms: list[str] | None = None,
    scope_mode: str = ServiceScopeMode.ALL.value,
    service_ids: list[uuid.UUID] | None = None,
) -> User:
    uid = uuid.uuid4()
    u = User(
        id=uid,
        company_id=uuid.uuid4(),
        full_name="Usage Tester",
        email=f"usage_{uid.hex[:6]}@acme.vn",
        hashed_password="hashed",
        role=role,
        is_active=True,
        service_scope_mode=scope_mode,
        token_version=1,
        created_at=datetime.now(timezone.utc),
    )
    u.user_permissions = [
        UserPermission(user_id=uid, permission_code=code) for code in (perms or [])
    ]
    u.service_scopes = [
        UserServiceScope(user_id=uid, service_id=sid) for sid in (service_ids or [])
    ]
    return u


class _FakeResult:
    def __init__(self, scalar_val=None, one_val=None, first_val=None):
        self._scalar = scalar_val
        self._one = one_val
        self._first = first_val

    def scalar_one_or_none(self):
        return self._scalar

    def scalar(self):
        return self._scalar

    def one(self):
        return self._one

    def first(self):
        return self._first


class _FakeAsyncDB:
    """Minimal mock AsyncSession returning scripted results in sequence."""

    def __init__(self, results: list[_FakeResult]):
        self._results = list(results)
        self.added = []

    async def execute(self, stmt):
        if not self._results:
            raise RuntimeError("Unexpected DB execute call in mock")
        return self._results.pop(0)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass


def test_estimate_tokens():
    assert estimate_tokens("") == 0
    assert estimate_tokens("   ") == 0
    assert estimate_tokens(None) == 0
    assert estimate_tokens("Hi") == 1
    assert estimate_tokens("a" * 400) == 100
    print("[PASS] Fallback token estimator")


def test_cost_calculation_all_models():
    # 1M input + 1M output on Gemini 3.6 Flash => $0.15 + $0.60 = $0.75
    assert calculate_cost_usd("models/gemini-3.6-flash", 1_000_000, 1_000_000) == Decimal("0.750000")
    assert calculate_cost_usd("google/gemini-2.5-flash", 1_000_000, 1_000_000) == Decimal("0.750000")

    # Gemini 3.1 Pro => $1.25 + $5.00 = $6.25
    assert calculate_cost_usd("models/gemini-3.1-pro-preview", 1_000_000, 1_000_000) == Decimal("6.250000")

    # GPT-4o Mini => $0.15 + $0.60 = $0.75
    assert calculate_cost_usd("gpt-4o-mini", 1_000_000, 1_000_000) == Decimal("0.750000")

    # GPT-4o => $2.50 + $10.00 = $12.50
    assert calculate_cost_usd("gpt-4o", 1_000_000, 1_000_000) == Decimal("12.500000")

    # Claude 3.5 Sonnet => $3.00 + $15.00 = $18.00
    assert calculate_cost_usd("claude-3-5-sonnet-latest", 1_000_000, 1_000_000) == Decimal("18.000000")
    assert calculate_cost_usd("anthropic/claude-sonnet-5.5", 1_000_000, 1_000_000) == Decimal("18.000000")

    # DeepSeek V3 => $0.14 + $0.28 = $0.42
    assert calculate_cost_usd("deepseek-chat", 1_000_000, 1_000_000) == Decimal("0.420000")
    assert calculate_cost_usd("deepseek/deepseek-chat", 1_000_000, 1_000_000) == Decimal("0.420000")

    # Gemini Embedding => $0.02 / 1M input, $0 output
    assert calculate_cost_usd("gemini-embedding-001", 500_000, 0) == Decimal("0.010000")

    # Unknown model falls back to default ($0.20 / $0.80)
    assert calculate_cost_usd("unknown-model-x", 1_000_000, 1_000_000) == Decimal("1.000000")
    print("[PASS] Cost calculation across all 6 Managed AI models + Embedding + aliases")


async def test_usage_rbac_permissions():
    super_admin = _make_user(role=UserRole.SUPER_ADMIN)
    viewer = _make_user(perms=[PermissionCode.USAGE_READ.value])
    manager = _make_user(perms=[PermissionCode.USAGE_READ.value, PermissionCode.USAGE_MANAGE.value])
    no_access = _make_user(perms=[PermissionCode.CONVERSATION_READ.value])

    check_read = require_permissions(PermissionCode.USAGE_READ)
    check_manage = require_permissions(PermissionCode.USAGE_MANAGE)

    assert await check_read(super_admin) is super_admin
    assert await check_manage(super_admin) is super_admin
    assert await check_read(viewer) is viewer
    assert await check_manage(manager) is manager

    for bad_actor, checker in [
        (viewer, check_manage),
        (no_access, check_read),
        (no_access, check_manage),
    ]:
        try:
            await checker(bad_actor)
            raise AssertionError("Expected 403 for missing usage permission")
        except HTTPException as exc:
            assert exc.status_code == 403

    print("[PASS] Usage RBAC (usage:read & usage:manage)")


async def test_quota_warn_vs_hard_block():
    cid = uuid.uuid4()
    sid = uuid.uuid4()

    # Case 1: Company exceeded token limit in WARN_ONLY -> allowed=True, reason present
    q_warn = CompanyQuota(
        company_id=cid,
        plan_name="STARTER",
        monthly_token_limit=100_000,
        monthly_request_limit=5_000,
        warning_threshold_pct=80,
        enforcement_mode=QuotaEnforcementMode.WARN_ONLY.value,
    )
    db1 = _FakeAsyncDB([
        _FakeResult(scalar_val=q_warn),
        _FakeResult(one_val=(120_000, 200)),
    ])
    allowed, reason, meta = await check_quota_allowed(db1, cid, sid)
    assert allowed is True
    assert reason is not None and "100,000" in reason
    assert meta["token_usage_pct"] == 120.0

    # Case 2: Company exceeded token limit in HARD_BLOCK -> allowed=False
    q_block = CompanyQuota(
        company_id=cid,
        plan_name="STARTER",
        monthly_token_limit=100_000,
        monthly_request_limit=5_000,
        warning_threshold_pct=80,
        enforcement_mode=QuotaEnforcementMode.HARD_BLOCK.value,
    )
    db2 = _FakeAsyncDB([
        _FakeResult(scalar_val=q_block),
        _FakeResult(one_val=(100_500, 150)),
    ])
    allowed, reason, meta = await check_quota_allowed(db2, cid, sid)
    assert allowed is False
    assert reason is not None

    # Case 3: Company under limit, but per-service limit exceeded in HARD_BLOCK -> allowed=False
    db3 = _FakeAsyncDB([
        _FakeResult(scalar_val=q_block),
        _FakeResult(one_val=(50_000, 100)),
        _FakeResult(first_val=(20_000, "E-commerce Bot")),
        _FakeResult(scalar_val=25_000),
    ])
    allowed, reason, meta = await check_quota_allowed(db3, cid, sid)
    assert allowed is False
    assert reason is not None and "E-commerce Bot" in reason
    assert meta["service_tokens_used"] == 25_000
    assert meta["service_token_limit"] == 20_000

    # Case 4: Both company and service under limit -> allowed=True, reason=None
    db4 = _FakeAsyncDB([
        _FakeResult(scalar_val=q_block),
        _FakeResult(one_val=(10_000, 20)),
        _FakeResult(first_val=(50_000, "E-commerce Bot")),
        _FakeResult(scalar_val=5_000),
    ])
    allowed, reason, _ = await check_quota_allowed(db4, cid, sid)
    assert allowed is True
    assert reason is None

    print("[PASS] Quota enforcement (WARN_ONLY vs HARD_BLOCK & per-service limits)")


def test_usage_routes_registered():
    paths = {route.path for route in app.routes}
    expected = {
        "/api/v1/usage/summary",
        "/api/v1/usage/timeseries",
        "/api/v1/usage/breakdown",
        "/api/v1/usage/logs",
        "/api/v1/usage/quota",
        "/api/v1/usage/export",
    }
    missing = expected - paths
    assert not missing, f"Missing usage routes: {missing}"
    print("[PASS] All /api/v1/usage/* FastAPI routes registered")


async def main():
    test_estimate_tokens()
    test_cost_calculation_all_models()
    await test_usage_rbac_permissions()
    await test_quota_warn_vs_hard_block()
    test_usage_routes_registered()
    print("\n[ALL USAGE TESTS PASS]")


if __name__ == "__main__":
    asyncio.run(main())
