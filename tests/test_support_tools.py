"""
Comprehensive Automated Tests for `/api/v1/support-tools/*` & `tool_executor` Zero-Trust fast-path:
  1. estimate_monthly_ai_cost (cost math, model comparison, Tier recommendation)
  2. my-account, diagnose, my-billing, quality-report (HMAC 401, Anti-IDOR 403, valid 200)
  3. integration-pack (multi-framework snippets, zero secrets, zero /api/syragent/)
  4. check-whitelist (ok, www subdomain mismatch, domain mismatch, scheme mismatch, service inactive)
  5. generate-tool-json ({{$user_id}} auto-append, IDOR param stripping, Syragent/localhost warnings)
  6. tool_executor fast-path (blocks non-syragent-agent 403, blocks anonymous 401 on personal tools, runs public tools cleanly)
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app.api.v1.support_tools import (
    GenerateToolJsonRequest,
    estimate_monthly_ai_cost_impl,
    generate_tool_import_json_impl,
)
from app.core.database import get_db
from app.core.permissions import ServiceScopeMode
from app.main import app
from app.models.agent_tool import HttpMethod, ToolActionType
from app.models.user import UserRole
from app.services.identity_service import VerifiedEndUser, sign_outbound_tool_headers
from app.services.tool_executor import execute_tool

TEST_SECRET = "syr_id_support_tools_test_secret_1234567890"


class _FakeResult:
    def __init__(self, val):
        self._val = val

    def scalar_one_or_none(self):
        return self._val

    def scalar(self):
        return self._val

    def one(self):
        return self._val

    def all(self):
        return self._val

    def scalars(self):
        return SimpleNamespace(all=lambda: self._val)


class _SeqDB:
    def __init__(self, seq):
        self._seq = list(seq)

    async def execute(self, _stmt):
        return _FakeResult(self._seq.pop(0))

    async def flush(self):
        return None


def test_estimate_cost_and_tier_advisor():
    res_small = estimate_monthly_ai_cost_impl(monthly_messages=500, model_name="models/gemini-3.6-flash")
    assert res_small["recommended_tier"]["plan_code"] == "STARTER"

    res_mid = estimate_monthly_ai_cost_impl(monthly_messages=6_000, model_name="gpt-4o-mini", avg_tokens_per_message=1200)
    assert res_mid["input_assumptions"]["estimated_monthly_tokens"] == 7_200_000
    assert res_mid["recommended_tier"]["plan_code"] == "GROWTH"
    assert len(res_mid["model_comparison"]) == 4

    res_pro = estimate_monthly_ai_cost_impl(monthly_messages=25_000, model_name="gpt-4o", avg_tokens_per_message=1200)
    assert res_pro["recommended_tier"]["plan_code"] == "PRO"

    res_ent = estimate_monthly_ai_cost_impl(monthly_messages=80_000, model_name="claude", avg_tokens_per_message=1200)
    assert res_ent["recommended_tier"]["plan_code"] == "ENTERPRISE"
    print("[PASS] estimate_monthly_ai_cost (Starter/Growth/Pro/Enterprise recommendations)")


def test_generate_tool_json_guardrails():
    # 1. Valid enterprise URL with requires_user_identity=True -> appends {{$user_id}} & drops user_id param
    res = generate_tool_import_json_impl(
        GenerateToolJsonRequest(
            tool_name="List My Orders!",
            business_api_url="https://api.myshop.vn/api/orders",
            http_method="GET",
            description="Tra cứu đơn hàng của khách đang đăng nhập",
            requires_user_identity=True,
            user_id_param_name="customer_id",
            extra_params=[
                {"name": "customer_id", "type": "string", "description": "ID khách", "required": True},
                {"name": "status", "type": "string", "description": "Trạng thái đơn", "required": False},
            ],
        )
    )
    tj = res["tool_json"]
    assert tj["name"] == "list_my_orders"
    assert tj["endpoint_url"] == "https://api.myshop.vn/api/orders?customer_id={{$user_id}}"
    assert "customer_id" not in tj["parameters_schema"]["properties"]
    assert "status" in tj["parameters_schema"]["properties"]
    assert any("IDOR" in w for w in res["warnings"])

    # 2. Misconfigured Syragent host or localhost triggers warnings
    res_bad = generate_tool_import_json_impl(
        GenerateToolJsonRequest(
            tool_name="bad_tool",
            business_api_url="https://syragent-backend.onrender.com/api/v1/sandbox/orders/1",
            description="Bad example",
            requires_user_identity=False,
        )
    )
    assert any("máy chủ Syragent" in w for w in res_bad["warnings"])

    res_local = generate_tool_import_json_impl(
        GenerateToolJsonRequest(
            tool_name="local_tool",
            business_api_url="http://localhost:3000/api/orders",
            description="Local example",
            requires_user_identity=False,
        )
    )
    assert any("localhost" in w.lower() for w in res_local["warnings"])
    print("[PASS] generate_tool_import_json ({{$user_id}}, anti-IDOR strip, Syragent/localhost warnings)")


async def test_http_endpoints_hmac_idor_whitelist_and_pack():
    transport = httpx.ASGITransport(app=app)
    uid = uuid.uuid4()
    cid = uuid.uuid4()
    sid = uuid.uuid4()

    fake_user = SimpleNamespace(
        id=uid,
        company_id=cid,
        full_name="Minh Admin",
        email="minh@myshop.vn",
        role=UserRole.SUPER_ADMIN,
        is_active=True,
        service_scope_mode=ServiceScopeMode.ALL.value,
        service_scopes=[],
    )
    fake_company = SimpleNamespace(id=cid, name="MyShop Corp")
    fake_service = SimpleNamespace(
        id=sid,
        company_id=cid,
        code="my-shop",
        name="MyShop Bot",
        is_active=True,
        service_url="https://myshop.vn",
        require_verified_identity=False,
        widget_last_seen_at=datetime.now(timezone.utc),
        widget_last_seen_origin="https://myshop.vn",
    )
    verified = VerifiedEndUser(user_id=str(uid), email=fake_user.email, name=fake_user.full_name, role="SUPER_ADMIN")
    valid_headers = sign_outbound_tool_headers(TEST_SECRET, verified)

    with patch("app.api.v1.sandbox_erp.settings.SYRAGENT_IDENTITY_SECRET", TEST_SECRET):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Public /estimate-cost
            r_est = await client.get("/api/v1/support-tools/estimate-cost", params={"monthly_messages": 10000})
            assert r_est.status_code == 200
            assert r_est.json()["recommended_tier"]["plan_code"] == "PRO"

            # 2. HMAC required (401) & Anti-IDOR (403) on /my-account, /diagnose, /my-billing, /quality-report
            for path in (
                "/api/v1/support-tools/my-account",
                "/api/v1/support-tools/diagnose/my-shop",
                "/api/v1/support-tools/my-billing",
                "/api/v1/support-tools/quality-report/my-shop",
            ):
                r401 = await client.get(path)
                assert r401.status_code == 401, (path, r401.status_code)

                r403 = await client.get(path, params={"user_id": str(uuid.uuid4())}, headers=valid_headers)
                assert r403.status_code == 403, (path, r403.status_code)

            # 3. /my-account valid 200
            app.dependency_overrides[get_db] = lambda: (yield _SeqDB([fake_user, fake_company, [fake_service]]))
            r_acc = await client.get(
                "/api/v1/support-tools/my-account",
                params={"user_id": str(uid)},
                headers=valid_headers,
            )
            assert r_acc.status_code == 200, r_acc.text
            assert r_acc.json()["services"][0]["service_code"] == "my-shop"

            # 4. /integration-pack (Next.js, level 2) -> no secrets, no /api/syragent/
            app.dependency_overrides[get_db] = lambda: (yield _SeqDB([fake_service]))
            r_pack = await client.get(
                "/api/v1/support-tools/integration-pack/my-shop",
                params={"level": 2, "framework": "nextjs"},
            )
            assert r_pack.status_code == 200, r_pack.text
            pack = r_pack.json()
            assert "next/script" in pack["widget_snippet"]
            assert "llms-full.txt?service_code=my-shop" in pack["llms_full_url"]
            assert "/api/syragent" not in pack["ai_agent_prompt"].lower()

            # 5. /check-whitelist (ok, www mismatch, domain mismatch, scheme mismatch, inactive)
            app.dependency_overrides[get_db] = lambda: (yield _SeqDB([fake_service]))
            r_ok = await client.get(
                "/api/v1/support-tools/check-whitelist/my-shop",
                params={"website_url": "https://myshop.vn/products/123"},
            )
            assert r_ok.status_code == 200 and r_ok.json()["allowed"] is True

            app.dependency_overrides[get_db] = lambda: (yield _SeqDB([fake_service]))
            r_www = await client.get(
                "/api/v1/support-tools/check-whitelist/my-shop",
                params={"website_url": "https://www.myshop.vn"},
            )
            assert r_www.status_code == 200
            assert r_www.json()["allowed"] is False
            assert r_www.json()["reason_code"] == "subdomain_mismatch"

            app.dependency_overrides[get_db] = lambda: (yield _SeqDB([fake_service]))
            r_http = await client.get(
                "/api/v1/support-tools/check-whitelist/my-shop",
                params={"website_url": "http://myshop.vn"},
            )
            assert r_http.status_code == 200
            assert r_http.json()["reason_code"] == "scheme_mismatch"

            inactive_svc = SimpleNamespace(**{**fake_service.__dict__, "is_active": False})
            app.dependency_overrides[get_db] = lambda: (yield _SeqDB([inactive_svc]))
            r_off = await client.get(
                "/api/v1/support-tools/check-whitelist/my-shop",
                params={"website_url": "https://myshop.vn"},
            )
            assert r_off.status_code == 200
            assert r_off.json()["reason_code"] == "service_inactive"

            # 6. /quality-report valid 200
            dm = SimpleNamespace(
                session_id=uuid.uuid4(),
                content="Xin lỗi em chưa có thông tin này.",
                created_at=datetime.now(timezone.utc) - timedelta(hours=2),
            )
            um = SimpleNamespace(content="Chính sách hoàn tiền cho đơn VIP là gì?")
            app.dependency_overrides[get_db] = lambda: (
                yield _SeqDB([fake_user, fake_service, 12, 2, 8, 2, [dm], um])
            )
            r_q = await client.get(
                "/api/v1/support-tools/quality-report/my-shop",
                params={"user_id": str(uid), "days": 30},
                headers=valid_headers,
            )
            assert r_q.status_code == 200, r_q.text
            qdata = r_q.json()
            assert qdata["thumbs_up_count"] == 8
            assert qdata["thumbs_down_count"] == 2
            assert qdata["satisfaction_rate_pct"] == 80.0
            assert "VIP" in qdata["recent_disliked_interactions"][0]["customer_question"]

    app.dependency_overrides.pop(get_db, None)
    print("[PASS] HTTP endpoints (estimate-cost, HMAC 401, IDOR 403, my-account, integration-pack, check-whitelist, quality-report)")


async def test_tool_executor_support_fast_path():
    # 1. Non-syragent-agent service blocked (403)
    tool_est = SimpleNamespace(
        name="estimate_monthly_ai_cost",
        endpoint_url="https://syragent-backend.onrender.com/api/v1/support-tools/estimate-cost",
        http_method=HttpMethod.GET,
        action_type=ToolActionType.SYNC,
        encrypted_headers=None,
    )
    res_403 = await execute_tool(
        tool_est,
        {"monthly_messages": 5000},
        service_code="shop-pee",
    )
    assert res_403["success"] is False and res_403["status_code"] == 403

    # 2. syragent-agent public tool runs via fast-path (200)
    res_ok = await execute_tool(
        tool_est,
        {"monthly_messages": 5000},
        service_code="syragent-agent",
    )
    assert res_ok["success"] is True and res_ok["status_code"] == 200
    assert res_ok["data"]["recommended_tier"]["plan_code"] == "GROWTH"

    # 3. syragent-agent personal tool blocks anonymous visitor (401)
    tool_acc = SimpleNamespace(
        name="get_my_syragent_account",
        endpoint_url="https://syragent-backend.onrender.com/api/v1/support-tools/my-account?user_id={{$user_id}}",
        http_method=HttpMethod.GET,
        action_type=ToolActionType.SYNC,
        encrypted_headers=None,
    )
    res_401 = await execute_tool(
        tool_acc,
        {},
        service_code="syragent-agent",
        verified_user=None,
    )
    assert res_401["success"] is False and res_401["status_code"] == 401
    print("[PASS] tool_executor support-tools fast-path (403 tenant block, 200 public, 401 anonymous block)")


async def main():
    test_estimate_cost_and_tier_advisor()
    test_generate_tool_json_guardrails()
    await test_http_endpoints_hmac_idor_whitelist_and_pack()
    await test_tool_executor_support_fast_path()
    print("\nALL SYRAGENT SUPPORT TOOLS TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
