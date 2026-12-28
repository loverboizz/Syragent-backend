"""
Comprehensive Unit & Security Tests for Enterprise End-User Identity Verification
and Zero-Trust Action Gateway Anti-IDOR Protection.

Run from `d:\\DATN\\backend`:
  D:\\DATN\\.venv\\Scripts\\python.exe tests/test_enterprise_identity.py
"""

import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
from jose import jwt

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")

sys.path.insert(0, os.path.abspath("."))

from app.api.v1 import chat as chat_api
from app.api.v1 import services as services_api
from app.core.database import get_db
from app.core.deps import get_current_active_user
from app.main import app
from app.models.agent import Agent
from app.models.agent_tool import AgentTool, HttpMethod, ToolActionType
from app.models.conversation import ConversationSession
from app.models.service import Service
from app.models.user import User, UserRole
from app.services import identity_service, tool_executor


class _FakeResult:
    def __init__(self, scalar_val=None, rows=None):
        self._scalar = scalar_val
        self._rows = list(rows or [])

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeDB:
    def __init__(self, results=None):
        self._results = list(results or [])
        self.added = []
        self.committed = False

    async def execute(self, stmt):
        if self._results:
            return self._results.pop(0)
        return _FakeResult()

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        self.committed = True


class _MockHTTPResponse:
    def __init__(self, status_code: int, json_data):
        self.status_code = status_code
        self._json = json_data
        self.text = json.dumps(json_data)

    def json(self):
        return self._json


class _CapturingAsyncClient:
    def __init__(self, response: _MockHTTPResponse, captured: list[dict]):
        self._response = response
        self._captured = captured

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, params=None, headers=None):
        self._captured.append({"method": "GET", "url": url, "params": params, "headers": dict(headers or {})})
        return self._response

    async def post(self, url, content=None, json=None, headers=None):
        self._captured.append({
            "method": "POST",
            "url": url,
            "content": content,
            "json": json,
            "headers": dict(headers or {}),
        })
        return self._response


def test_jwt_sign_verify_and_rejection():
    secret = identity_service.generate_identity_secret()
    assert secret.startswith("syr_id_") and len(secret) >= 40

    enc = identity_service.encrypt_identity_secret(secret)
    assert enc != secret
    assert identity_service.decrypt_identity_secret(enc) == secret

    token = identity_service.sign_enterprise_identity_token(
        secret,
        "SP-8899",
        name="Nguyễn Văn An",
        email="an@shopee.vn",
        role="customer",
        metadata={"tier": "Gold"},
    )
    user = identity_service.verify_enterprise_identity_token(token, secret)
    assert user.user_id == "SP-8899"
    assert user.name == "Nguyễn Văn An"
    assert user.email == "an@shopee.vn"
    assert user.role == "customer"
    assert user.metadata == {"tier": "Gold"}
    assert user.session_visitor_key == "ext_user:SP-8899"

    # Expired token rejected
    expired = identity_service.sign_enterprise_identity_token(secret, "SP-8899", expires_in_seconds=-10)
    try:
        identity_service.verify_enterprise_identity_token(expired, secret)
        raise AssertionError("Expired token should fail")
    except identity_service.IdentityVerificationError:
        pass

    # Forged / rotated secret rejected
    other_secret = identity_service.generate_identity_secret()
    try:
        identity_service.verify_enterprise_identity_token(token, other_secret)
        raise AssertionError("Wrong secret should fail")
    except identity_service.IdentityVerificationError:
        pass

    # Token missing `exp` rejected
    no_exp = jwt.encode({"sub": "SP-8899"}, secret, algorithm="HS256")
    try:
        identity_service.verify_enterprise_identity_token(no_exp, secret)
        raise AssertionError("Token without exp should fail")
    except identity_service.IdentityVerificationError:
        pass

    print("[PASS] HS256 JWT verification, Fernet encryption & expired/forged/missing-exp rejection")


async def test_zero_trust_tool_injection_and_anti_idor():
    secret = identity_service.generate_identity_secret()
    user_an = identity_service.VerifiedEndUser(
        user_id="SP-8899",
        email="an@shopee.vn",
        name="Nguyễn Văn An",
        role="customer",
    )

    get_tool = AgentTool(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        name="check_my_orders",
        description="Check current user's orders",
        parameters_schema={"type": "object", "properties": {}},
        action_type=ToolActionType.SYNC,
        endpoint_url="https://api.shopee.example/users/{{$user_id}}/orders",
        http_method=HttpMethod.GET,
        is_active=True,
    )

    # 1. Anonymous user blocked cleanly with 401 (never hits outbound HTTP)
    captured_anon = []
    with patch.object(tool_executor.httpx, "AsyncClient", return_value=_CapturingAsyncClient(_MockHTTPResponse(200, {}), captured_anon)):
        anon_res = await tool_executor.execute_tool(get_tool, {}, verified_user=None, identity_secret=secret)
    assert anon_res["success"] is False
    assert anon_res["status_code"] == 401
    assert len(captured_anon) == 0

    # 2. Verified user SP-8899 — even if LLM tries to pass attacker user_id="SP-9999",
    #    server-side {{$user_id}} & signed headers lock strictly to SP-8899!
    captured_get = []
    with patch.object(
        tool_executor.httpx,
        "AsyncClient",
        return_value=_CapturingAsyncClient(_MockHTTPResponse(200, {"orders": ["ORD-AN-1"]}), captured_get),
    ):
        res_get = await tool_executor.execute_tool(
            get_tool,
            {"user_id": "SP-9999"},  # Simulated Prompt Injection IDOR attempt
            verified_user=user_an,
            identity_secret=secret,
        )
    assert res_get["success"] is True
    assert len(captured_get) == 1
    req = captured_get[0]
    assert req["url"] == "https://api.shopee.example/users/SP-8899/orders", req["url"]
    hdrs = req["headers"]
    assert hdrs["X-Syragent-User-Id"] == "SP-8899"
    assert hdrs["X-Syragent-User-Email"] == "an@shopee.vn"
    assert hdrs["X-Syragent-User-Role"] == "customer"
    assert identity_service.verify_outbound_tool_signature(
        secret=secret,
        timestamp=hdrs["X-Syragent-Timestamp"],
        user_id=hdrs["X-Syragent-User-Id"],
        signature=hdrs["X-Syragent-Signature"],
        body_bytes=b"",
    )

    # 3. POST tool verifies byte-for-byte HMAC signature over JSON body bytes
    post_tool = AgentTool(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        name="create_refund",
        description="Create refund for logged-in user",
        parameters_schema={"type": "object", "properties": {"order_id": {"type": "string"}}},
        action_type=ToolActionType.ASYNC_TICKET,
        endpoint_url="https://api.shopee.example/users/{{$user_id}}/refunds",
        http_method=HttpMethod.POST,
        is_active=True,
    )
    captured_post = []
    with patch.object(
        tool_executor.httpx,
        "AsyncClient",
        return_value=_CapturingAsyncClient(_MockHTTPResponse(201, {"ticket": "RF-1"}), captured_post),
    ):
        res_post = await tool_executor.execute_tool(
            post_tool,
            {"order_id": "ORD-AN-1", "contact": "{{$user_email}}"},
            verified_user=user_an,
            identity_secret=secret,
        )
    assert res_post["success"] is True
    p_req = captured_post[0]
    assert p_req["url"] == "https://api.shopee.example/users/SP-8899/refunds"
    sent_body = p_req["content"]
    assert isinstance(sent_body, bytes)
    assert json.loads(sent_body.decode("utf-8"))["contact"] == "an@shopee.vn"
    assert identity_service.verify_outbound_tool_signature(
        secret=secret,
        timestamp=p_req["headers"]["X-Syragent-Timestamp"],
        user_id="SP-8899",
        signature=p_req["headers"]["X-Syragent-Signature"],
        body_bytes=sent_body,
    )

    print("[PASS] Zero-Trust Action Gateway: {{$user_id}}/email injection, Anti-IDOR lock & byte-exact HMAC signature")


async def test_chat_hybrid_vs_strict_and_session_isolation():
    secret = identity_service.generate_identity_secret()
    enc_secret = identity_service.encrypt_identity_secret(secret)

    svc = Service(
        id=uuid.uuid4(),
        company_id=uuid.uuid4(),
        name="Shopee Support",
        code="shopee-svc",
        service_url="https://shopee.vn",
        is_active=True,
        encrypted_identity_secret=enc_secret,
        require_verified_identity=False,
    )
    agent = Agent(
        id=uuid.uuid4(),
        service_id=svc.id,
        llm_provider="openai",
        model_name="gpt-4o-mini",
        system_prompt="Trợ lý Shopee",
        temperature=0.2,
    )
    svc.agent = agent

    token_an = identity_service.sign_enterprise_identity_token(
        secret, "SP-8899", name="Nguyễn Văn An", email="an@shopee.vn", role="customer"
    )
    bad_token = identity_service.sign_enterprise_identity_token(
        identity_service.generate_identity_secret(), "SP-8899"
    )

    chat_api.chat_rate_limiter.reset()
    fake_db = _FakeDB([])

    async def _override_db():
        yield fake_db

    captured_calls = []

    async def _fake_answer_rag_query(**kwargs):
        captured_calls.append(kwargs)
        return "Đã kiểm tra xong!", [], {}

    async def _fake_stream_rag_query(**kwargs):
        captured_calls.append(kwargs)
        yield 'data: {"type": "token", "token": "OK"}\n\n'
        yield 'data: {"type": "done"}\n\n'

    app.dependency_overrides[get_db] = _override_db
    try:
        with (
            patch.object(chat_api, "check_quota_allowed", AsyncMock(return_value=(True, None, {}))),
            patch.object(chat_api, "answer_rag_query", side_effect=_fake_answer_rag_query),
            patch.object(chat_api, "stream_rag_query", side_effect=_fake_stream_rag_query),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Hybrid mode (require_verified_identity=False): anonymous guest allowed
                fake_db._results = [_FakeResult(scalar_val=svc)]
                r_guest = await client.post("/api/v1/chat/shopee-svc", json={"question": "Phí ship?"})
                assert r_guest.status_code == 200
                assert captured_calls[-1]["verified_user"] is None

                # 2. Forged token rejected with 401 even in Hybrid mode
                fake_db._results = [_FakeResult(scalar_val=svc)]
                r_forged = await client.post(
                    "/api/v1/chat/shopee-svc",
                    json={"question": "Đơn của tôi"},
                    headers={"X-Syragent-Identity": bad_token},
                )
                assert r_forged.status_code == 401

                # 3. Strict mode (require_verified_identity=True): anonymous rejected 401
                svc.require_verified_identity = True
                fake_db._results = [_FakeResult(scalar_val=svc)]
                r_strict_anon = await client.post("/api/v1/chat/shopee-svc", json={"question": "Xin chào"})
                assert r_strict_anon.status_code == 401

                # 4. Strict mode with valid JWT succeeds, locks session to ext_user:SP-8899 & stores user metadata
                fake_db.added.clear()
                fake_db._results = [
                    _FakeResult(scalar_val=svc),  # select Service
                    _FakeResult(scalar_val=None), # select existing ConversationSession
                    _FakeResult(rows=[]),         # history messages
                ]
                r_verified = await client.post(
                    "/api/v1/chat/shopee-svc/stream",
                    json={"question": "Kiểm tra đơn của tôi", "visitor_id": "vis_browser_shared"},
                    headers={"X-Syragent-Identity": token_an},
                )
                assert r_verified.status_code == 200
                created_sessions = [obj for obj in fake_db.added if isinstance(obj, ConversationSession)]
                assert len(created_sessions) == 1
                sess = created_sessions[0]
                assert sess.visitor_id == "ext_user:SP-8899"
                assert sess.external_user_id == "SP-8899"
                assert sess.external_user_name == "Nguyễn Văn An"
                assert sess.external_user_email == "an@shopee.vn"
                assert sess.external_user_role == "customer"
                assert captured_calls[-1]["verified_user"].user_id == "SP-8899"
                assert "Nguyễn Văn An" in (captured_calls[-1]["runtime_context"] or "")
    finally:
        app.dependency_overrides.clear()
        chat_api.chat_rate_limiter.reset()

    print("[PASS] Chat Hybrid vs Strict mode, 401 forged/missing rejection & ext_user:{sub} session isolation")


async def test_service_identity_config_and_rotate():
    company_id = uuid.uuid4()
    admin = User(
        id=uuid.uuid4(),
        company_id=company_id,
        full_name="Admin",
        email="admin@shopee.vn",
        hashed_password="x",
        role=UserRole.SUPER_ADMIN,
        is_active=True,
        service_scope_mode="ALL",
        token_version=1,
        created_at=datetime.now(timezone.utc),
    )
    admin.user_permissions = []
    admin.service_scopes = []

    legacy_svc = Service(
        id=uuid.uuid4(),
        company_id=company_id,
        name="Legacy Service",
        code="legacy-svc",
        service_url="https://shopee.vn",
        is_active=True,
        encrypted_identity_secret=None,
        require_verified_identity=False,
    )

    fake_db = _FakeDB([])

    async def _override_db():
        yield fake_db

    async def _override_user():
        return admin

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_active_user] = _override_user
    try:
        with patch.object(services_api, "verify_service_access", AsyncMock(return_value=legacy_svc)):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Lazy-init generates secret for legacy service
                r1 = await client.get(f"/api/v1/services/{legacy_svc.id}/identity-config")
                assert r1.status_code == 200, r1.text
                first_secret = r1.json()["identity_secret"]
                assert first_secret.startswith("syr_id_")

                # Sign a token with old secret
                old_tok = identity_service.sign_enterprise_identity_token(first_secret, "SP-8899")
                assert identity_service.verify_enterprise_identity_token(old_tok, first_secret).user_id == "SP-8899"

                # 2. Rotate invalidates old secret immediately
                r2 = await client.post(f"/api/v1/services/{legacy_svc.id}/identity-secret/rotate")
                assert r2.status_code == 200, r2.text
                new_secret = r2.json()["identity_secret"]
                assert new_secret != first_secret
                try:
                    identity_service.verify_enterprise_identity_token(old_tok, new_secret)
                    raise AssertionError("Old JWT must fail after secret rotation")
                except identity_service.IdentityVerificationError:
                    pass
    finally:
        app.dependency_overrides.clear()

    print("[PASS] Service identity-config lazy-init & secret rotation invalidates old JWTs")


async def main():
    test_jwt_sign_verify_and_rejection()
    await test_zero_trust_tool_injection_and_anti_idor()
    await test_chat_hybrid_vs_strict_and_session_isolation()
    await test_service_identity_config_and_rotate()
    print("\n[ALL ENTERPRISE USER IDENTITY TESTS PASS]")


if __name__ == "__main__":
    asyncio.run(main())
