"""
Regression tests for Phase 1 (P0) Backend Security, ORM & Validation fixes:
  - P0-BE-1: Block ext_user: spoofing on unauthenticated /stream, /history, /feedback
  - P0-BE-2: Require auth+RBAC on /sandbox/syragent/* & /test-sample-tool; block cross-tenant fast-path
  - P0-BE-3: Close Anti-SSRF bypasses (sandbox path, IPv4-mapped metadata, CGNAT, obfuscated IPv4,
             userinfo, placeholder-in-host, DNS-to-private, path traversal)
  - P0-BE-4: Verify ORM relationships no longer use cascading lazy="selectin" bombs
  - P0-BE-6: Strict WidgetConfigSchema blocks Stored XSS payloads in avatar_value / primary_color
  - P0-BE-7: demo-shopabc rejects empty IDENTITY_SECRET & NaN timestamp replay
"""
import asyncio
import importlib.util
import socket
import uuid
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from app.core.database import get_db
from app.main import app
from app.models.agent import Agent
from app.models.agent_tool import AgentTool, HttpMethod
from app.models.company import Company
from app.models.conversation import ConversationSession
from app.models.service import Service
from app.schemas.service import WidgetConfigSchema
from app.services import tool_executor
from app.services.identity_service import encrypt_identity_secret, generate_identity_secret
from app.services.tool_validator import validate_endpoint_url


class _ScalarResult:
    def __init__(self, val):
        self._val = val

    def scalar_one_or_none(self):
        return self._val


class _SimpleDB:
    def __init__(self, results):
        self._results = list(results)

    def add(self, _obj):
        pass

    async def execute(self, _stmt):
        return _ScalarResult(self._results.pop(0) if self._results else None)

    async def flush(self):
        pass

    async def commit(self):
        pass

    async def rollback(self):
        pass


async def test_p0_be_1_block_ext_user_spoofing():
    svc = Service(
        id=uuid.uuid4(),
        company_id=uuid.uuid4(),
        name="Hybrid Shop",
        code="hybrid-shop",
        service_url="https://shop.example.com",
        is_active=True,
        encrypted_identity_secret=encrypt_identity_secret(generate_identity_secret()),
        require_verified_identity=False,
    )
    svc.agent = Agent(
        id=uuid.uuid4(),
        service_id=svc.id,
        llm_provider="google",
        model_name="models/gemini-3.6-flash",
    )

    for method, url, kwargs in [
        ("GET", "/api/v1/chat/hybrid-shop/history?visitor_id=ext_user:VICTIM-1", {}),
        ("GET", "/api/v1/chat/hybrid-shop/history?visitor_id=EXT_USER:VICTIM-1", {}),
        ("POST", "/api/v1/chat/hybrid-shop/stream", {"json": {"question": "hi", "visitor_id": "ext_user:VICTIM-1"}}),
        (
            "POST",
            f"/api/v1/chat/hybrid-shop/messages/{uuid.uuid4()}/feedback",
            {"json": {"visitor_id": "ext_user:VICTIM-1", "feedback": "down"}},
        ),
    ]:
        async def _override_db():
            yield _SimpleDB([svc])

        app.dependency_overrides[get_db] = _override_db
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                with patch("app.api.v1.chat.check_quota_allowed", return_value=(True, None, {})):
                    r = await client.request(method, url, **kwargs)
                    assert r.status_code == 403, f"Expected 403 for {method} {url}, got {r.status_code}: {r.text}"
        finally:
            app.dependency_overrides.clear()

    print("[PASS] P0-BE-1: Unauthenticated ext_user: spoofing blocked with 403 across /stream, /history, /feedback")


async def test_p0_be_2_sandbox_auth_and_fastpath_isolation():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for method, url, kwargs in [
            ("GET", "/api/v1/sandbox/syragent/account-lookup?keyword=a", {}),
            ("GET", "/api/v1/sandbox/syragent/diagnose/syragent-agent", {}),
            ("GET", "/api/v1/sandbox/syragent/embed-code/syragent-agent", {}),
            ("POST", "/api/v1/sandbox/test-sample-tool", {"json": {"tool_name": "lookup_syragent_account"}}),
        ]:
            r = await client.request(method, url, **kwargs)
            assert r.status_code == 401, f"Expected 401 unauthenticated for {url}, got {r.status_code}"

    # Tenant tool calling internal sandbox without company_id must be blocked with 403
    internal_tool = AgentTool(
        name="sneaky_lookup",
        description="try reading all tenants",
        http_method=HttpMethod.GET,
        endpoint_url="https://syragent-backend.onrender.com/api/v1/sandbox/syragent/account-lookup",
        parameters_schema={},
        is_active=True,
    )
    res = await tool_executor.execute_tool(
        internal_tool,
        {"keyword": "@"},
        service_code="evil-tenant-svc",
        company_id=None,
    )
    assert res["success"] is False and res["status_code"] == 403, res

    print("[PASS] P0-BE-2: Sandbox DB routes require auth+RBAC & cross-tenant fast-path blocked")


async def test_p0_be_3_ssrf_bypasses_closed():
    # Always blocked (even in dev)
    always_blocked = [
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://[::ffff:100.100.100.200]/latest/meta-data/",
        "http://metadata.google.internal./computeMetadata/v1/",
        "http://2852039166/latest/meta-data/",  # 169.254.169.254 decimal
        "http://0xa9fea9fe/latest/meta-data/",  # 169.254.169.254 hex
        "https://user:pass@api.stripe.com/v1/charges",
        "https://{host}/api/orders",
    ]
    for url in always_blocked:
        for override in (True, False):
            ok, _ = validate_endpoint_url(url, allow_private_override=override)
            assert ok is False, f"Must ALWAYS be blocked: {url}"

    # Blocked in production
    prod_blocked = [
        "http://127.0.0.1:8080/api/v1/sandbox/other",
        "http://10.0.0.1/api/v1/sandbox/secret",
        "http://100.64.0.1/cgnat-internal",
        "http://127.1/admin",
        "http://0x7f000001/admin",
        "http://printer.local/status",
    ]
    for url in prod_blocked:
        ok, _ = validate_endpoint_url(url, allow_private_override=False)
        assert ok is False, f"Must be blocked in production: {url}"

    # DNS resolving to private IP must be blocked in production
    fake_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
    with patch("app.services.tool_validator.socket.getaddrinfo", return_value=fake_dns):
        ok, _ = validate_endpoint_url("https://rebind.attacker.example/hook", allow_private_override=False)
        assert ok is False, "DNS resolving to 127.0.0.1 must be blocked"

    # Bare dot-segment path traversal argument in execute_tool must be blocked
    trav_tool = AgentTool(
        name="orders",
        description="orders",
        http_method=HttpMethod.GET,
        endpoint_url="https://api.shop.example/orders/{order_id}",
        parameters_schema={},
        is_active=True,
    )
    res = await tool_executor.execute_tool(trav_tool, {"order_id": ".."})
    assert res["success"] is False and res["status_code"] == 400, res

    print("[PASS] P0-BE-3: All Anti-SSRF bypasses & path traversal blocked")


def test_p0_be_4_orm_no_cascade_selectin():
    for cls, attr in [
        (Company, "users"),
        (Company, "services"),
        (Service, "conversations"),
        (Agent, "knowledge_chunks"),
        (Agent, "tools"),
        (ConversationSession, "messages"),
    ]:
        rel = cls.__mapper__.relationships[attr]
        assert rel.lazy == "select", f"{cls.__name__}.{attr} still has lazy={rel.lazy!r}"
    print("[PASS] P0-BE-4: Heavy ORM relationships set to lazy='select' (cascade bomb eliminated)")


def test_p0_be_6_widget_config_xss_validation():
    # Valid config passes
    valid = WidgetConfigSchema(
        agent_name="ShopABC",
        avatar_type="image",
        avatar_value="https://cdn.example.com/bot.png",
        primary_color="#0284c7",
        position="right",
        starter_prompts=["Xin chào", "Kiểm tra đơn"],
    )
    assert valid.avatar_value == "https://cdn.example.com/bot.png"

    # XSS / invalid payloads rejected
    for bad_payload in [
        {"avatar_type": "image", "avatar_value": 'https://x.com/a.png" onerror="alert(1)'},
        {"avatar_type": "image", "avatar_value": "javascript:alert(1)"},
        {"primary_color": "red; background:url(javascript:alert(1))"},
        {"position": "top"},
    ]:
        try:
            WidgetConfigSchema(**bad_payload)
            raise AssertionError(f"Expected ValidationError for {bad_payload}")
        except ValidationError:
            pass
    print("[PASS] P0-BE-6: WidgetConfigSchema blocks Stored XSS payloads")


def test_p0_be_7_demo_shopabc_verifier():
    spec = importlib.util.spec_from_file_location("demo_shopabc_app", r"D:\DATN\demo-shopabc\app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _FakeReq:
        def __init__(self, headers):
            self.headers = headers

    # 1. Empty secret must fail closed (500), never sign with b""
    mod.IDENTITY_SECRET = ""
    try:
        mod.verify_syragent_request(_FakeReq({"X-Syragent-Timestamp": "1", "X-Syragent-User-Id": "u"}), b"")
        raise AssertionError("Expected 500 on empty IDENTITY_SECRET")
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 500

    # 2. NaN timestamp must fail with 401
    mod.IDENTITY_SECRET = "valid-demo-secret"
    try:
        mod.verify_syragent_request(
            _FakeReq({"X-Syragent-Timestamp": "nan", "X-Syragent-User-Id": "KH-8899", "X-Syragent-Signature": "sha256=x"}),
            b"",
        )
        raise AssertionError("Expected 401 on NaN timestamp")
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 401

    print("[PASS] P0-BE-7: demo-shopabc blocks empty secret & NaN replay")


if __name__ == "__main__":
    asyncio.run(test_p0_be_1_block_ext_user_spoofing())
    asyncio.run(test_p0_be_2_sandbox_auth_and_fastpath_isolation())
    asyncio.run(test_p0_be_3_ssrf_bypasses_closed())
    test_p0_be_4_orm_no_cascade_selectin()
    test_p0_be_6_widget_config_xss_validation()
    test_p0_be_7_demo_shopabc_verifier()
    print("[ALL P0 BACKEND SECURITY & FIX TESTS PASS]")
