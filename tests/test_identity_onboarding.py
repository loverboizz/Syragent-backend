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


if __name__ == "__main__":
    test_expired_code()
    test_inspector()
    test_health()
    print("[ALL ENTERPRISE ONBOARDING TESTS PASS]")
