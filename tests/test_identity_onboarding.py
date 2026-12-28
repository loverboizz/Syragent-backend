"""Enterprise onboarding helpers: expired-token code, token inspector, runtime LLM health."""
import time

from jose import jwt

from app.services.identity_service import (
    IdentityTokenExpiredError,
    inspect_enterprise_identity_token,
    verify_enterprise_identity_token,
)
from app.services.rag_service import get_llm_runtime_health

SECRET = "test-secret-123"


def _tok(secret=SECRET, **over):
    claims = {"sub": "KH-1", "name": "Minh", "email": "m@x.vn", "role": "vip", "exp": int(time.time()) + 600}
    claims.update(over)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, secret, algorithm="HS256")


def test_expired_code():
    try:
        verify_enterprise_identity_token(_tok(exp=int(time.time()) - 30), SECRET)
        raise AssertionError("expected expiry")
    except IdentityTokenExpiredError as exc:
        assert exc.code == "identity_expired"
    print("[PASS] expired token -> identity_expired")


def test_inspector():
    ok = inspect_enterprise_identity_token(_tok(), SECRET)
    assert ok["valid"] and ok["claims"]["sub"] == "KH-1" and 0 < ok["expires_in_seconds"] <= 600

    exp = inspect_enterprise_identity_token(_tok(exp=int(time.time()) - 60), SECRET)
    assert not exp["valid"] and exp["code"] == "identity_expired" and exp["expires_in_seconds"] < 0

    bad = inspect_enterprise_identity_token(_tok(secret="other"), SECRET)
    assert not bad["valid"] and bad["code"] == "identity_invalid" and "chữ ký" in bad["message"]
    assert bad["claims"] is None

    noexp = inspect_enterprise_identity_token(jwt.encode({"sub": "u"}, SECRET, algorithm="HS256"), SECRET)
    assert not noexp["valid"]

    assert not inspect_enterprise_identity_token("abc", SECRET)["valid"]
    assert not inspect_enterprise_identity_token("", SECRET)["valid"]
    print("[PASS] token inspector (valid / expired / wrong secret / missing exp / malformed)")


def test_health():
    h = get_llm_runtime_health()
    assert {"gemini_direct_healthy", "embedding_google_healthy"} <= set(h)
    print("[PASS] llm runtime health")


def test_gateway_drops_llm_identity_override():
    """Regression: LLM arg colliding with ?customer_id={{$user_id}} must not be sent twice."""
    import asyncio

    import httpx

    from app.models.agent_tool import AgentTool, HttpMethod
    from app.services import tool_executor
    from app.services.identity_service import VerifiedEndUser

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"ok": True})

    real_client = httpx.AsyncClient
    tool_executor.httpx.AsyncClient = lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    try:
        tool = AgentTool(
            name="t", description="d", http_method=HttpMethod.GET,
            endpoint_url="https://api.shop.example/orders?customer_id={{$user_id}}",
            parameters_schema={"type": "object", "properties": {}}, encrypted_headers=None, is_active=True,
        )
        user = VerifiedEndUser(user_id="KH-8899")
        res = asyncio.run(tool_executor.execute_tool(
            tool, {"customer_id": "KH-0001", "status": "open"}, verified_user=user, identity_secret=SECRET
        ))
    finally:
        tool_executor.httpx.AsyncClient = real_client

    assert res["success"], res
    assert "KH-0001" not in captured["url"] and captured["url"].count("customer_id=") == 1, captured
    assert "customer_id=KH-8899" in captured["url"] and "status=open" in captured["url"], captured
    print("[PASS] gateway drops LLM override of identity-bound query param")


if __name__ == "__main__":
    test_expired_code()
    test_inspector()
    test_gateway_drops_llm_identity_override()
    test_health()
    print("[ALL ENTERPRISE ONBOARDING TESTS PASS]")
