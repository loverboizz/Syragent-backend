"""
End-to-end verification tests for Syragent Level 2 Integration (`syragent-agent`):
  1. GET /api/v1/auth/syragent-token (HS256 JWT issuance from env SYRAGENT_IDENTITY_SECRET)
  2. GET /api/v1/sandbox/syragent/my-account (Zero-Trust HMAC verification + replay + anti-IDOR)
"""

import asyncio
import time
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app.core.database import get_db
from app.core.deps import get_current_active_user
from app.core.permissions import ServiceScopeMode
from app.main import app
from app.models.user import UserRole
from app.services.identity_service import (
    IdentityVerificationError,
    VerifiedEndUser,
    inspect_enterprise_identity_token,
    sign_outbound_tool_headers,
    verify_enterprise_identity_token,
)

TEST_SECRET = "syr_id_unit_test_secret_value_not_real_1234567890"


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return SimpleNamespace(all=lambda: self._value)


class _FakeAsyncSession:
    def __init__(self, results):
        self._results = list(results)

    async def execute(self, _stmt):
        return _FakeResult(self._results.pop(0))


def _make_user(user_id=None, company_id=None, scope_mode=ServiceScopeMode.ALL.value):
    return SimpleNamespace(
        id=user_id or uuid.uuid4(),
        company_id=company_id or uuid.uuid4(),
        full_name="Nguyễn Văn Minh",
        email="minh@enterprise.vn",
        role=UserRole.SUPER_ADMIN,
        is_active=True,
        service_scope_mode=scope_mode,
        service_scopes=[],
    )


async def test_syragent_token_route():
    transport = httpx.ASGITransport(app=app)
    fake_user = _make_user()

    # 1. Unauthenticated caller must get 401
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res_unauth = await client.get("/api/v1/auth/syragent-token")
        assert res_unauth.status_code == 401, res_unauth.text

    # 2. Authenticated caller when SYRAGENT_IDENTITY_SECRET is missing -> 503
    app.dependency_overrides[get_current_active_user] = lambda: fake_user
    try:
        with patch("app.api.v1.auth.settings.SYRAGENT_IDENTITY_SECRET", ""):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                res_missing = await client.get("/api/v1/auth/syragent-token")
                assert res_missing.status_code == 503, res_missing.text

        # 3. Authenticated caller with configured SYRAGENT_IDENTITY_SECRET -> valid HS256 JWT
        with patch("app.api.v1.auth.settings.SYRAGENT_IDENTITY_SECRET", TEST_SECRET):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                res_ok = await client.get("/api/v1/auth/syragent-token")
                assert res_ok.status_code == 200, res_ok.text
                body = res_ok.json()
                assert body["expires_in"] == 1800
                token = body["identity_token"]
                assert token.count(".") == 2

                # Verify signature & claims using Syragent's verifier
                verified = verify_enterprise_identity_token(token, TEST_SECRET)
                assert verified.user_id == str(fake_user.id)
                assert verified.email == "minh@enterprise.vn"
                assert verified.name == "Nguyễn Văn Minh"
                assert verified.role == "SUPER_ADMIN"
                assert verified.metadata.get("company_id") == str(fake_user.company_id)

                diag = inspect_enterprise_identity_token(token, TEST_SECRET)
                assert diag["valid"] is True
                assert diag["code"] == "ok"

                # Wrong secret must fail
                try:
                    verify_enterprise_identity_token(token, "syr_id_wrong_secret")
                    raise AssertionError("Expected IdentityVerificationError for wrong secret")
                except IdentityVerificationError:
                    pass
    finally:
        app.dependency_overrides.pop(get_current_active_user, None)

    print("[PASS] GET /api/v1/auth/syragent-token (401 unauth, 503 missing secret, 200 valid HS256 JWT)")


async def test_personal_api_hmac_and_anti_idor():
    transport = httpx.ASGITransport(app=app)
    uid = uuid.uuid4()
    cid = uuid.uuid4()
    fake_user = _make_user(user_id=uid, company_id=cid)
    fake_company = SimpleNamespace(id=cid, name="Acme Enterprise")
    fake_services = [
        SimpleNamespace(
            code="syragent-agent",
            name="Hướng dẫn sử dụng Syragent",
            is_active=True,
            service_url="https://syragent-frontend.vercel.app/dashboard",
            require_verified_identity=False,
        )
    ]

    verified_end_user = VerifiedEndUser(
        user_id=str(uid),
        email=fake_user.email,
        name=fake_user.full_name,
        role="SUPER_ADMIN",
    )

    def _override_db():
        yield _FakeAsyncSession([fake_user, fake_company, fake_services])

    app.dependency_overrides[get_db] = _override_db
    try:
        # 1. Missing env secret -> 503
        with patch("app.api.v1.sandbox_erp.settings.SYRAGENT_IDENTITY_SECRET", ""):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r503 = await client.get("/api/v1/sandbox/syragent/my-account")
                assert r503.status_code == 503, r503.text

        with patch("app.api.v1.sandbox_erp.settings.SYRAGENT_IDENTITY_SECRET", TEST_SECRET):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 2. Missing headers -> 401
                r_no_hdr = await client.get("/api/v1/sandbox/syragent/my-account")
                assert r_no_hdr.status_code == 401, r_no_hdr.text

                # 3. Bad signature -> 401
                bad_headers = sign_outbound_tool_headers("syr_id_wrong", verified_end_user)
                r_bad_sig = await client.get("/api/v1/sandbox/syragent/my-account", headers=bad_headers)
                assert r_bad_sig.status_code == 401, r_bad_sig.text

                # 4. Replay (> 300s old) -> 401
                stale_headers = sign_outbound_tool_headers(
                    TEST_SECRET, verified_end_user, timestamp=int(time.time()) - 400
                )
                r_stale = await client.get("/api/v1/sandbox/syragent/my-account", headers=stale_headers)
                assert r_stale.status_code == 401, r_stale.text

                # 5. Valid HMAC + mismatched ?user_id -> 403 Anti-IDOR
                valid_headers = sign_outbound_tool_headers(TEST_SECRET, verified_end_user)
                r_idor = await client.get(
                    "/api/v1/sandbox/syragent/my-account",
                    params={"user_id": str(uuid.uuid4())},
                    headers=valid_headers,
                )
                assert r_idor.status_code == 403, r_idor.text

                # 6. Valid HMAC + matching ?user_id -> 200 personal data
                r_ok = await client.get(
                    "/api/v1/sandbox/syragent/my-account",
                    params={"user_id": str(uid)},
                    headers=valid_headers,
                )
                assert r_ok.status_code == 200, r_ok.text
                data = r_ok.json()
                assert data["verified"] is True
                assert data["user"]["id"] == str(uid)
                assert data["company"]["name"] == "Acme Enterprise"
                assert data["total_services"] == 1
                assert data["services"][0]["service_code"] == "syragent-agent"
    finally:
        app.dependency_overrides.pop(get_db, None)

    print("[PASS] GET /api/v1/sandbox/syragent/my-account (503, 401 missing/bad/replay, 403 anti-IDOR, 200 valid HMAC)")


async def main():
    await test_syragent_token_route()
    await test_personal_api_hmac_and_anti_idor()
    print("\nALL SYRAGENT LEVEL 2 INTEGRATION TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
