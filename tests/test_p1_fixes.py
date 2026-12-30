"""
Regression tests for Phase 2 (P1) Backend fixes:
  - Origin whitelist rejects userinfo (https://allowed.com:443@evil.com) & http downgrade in prod
  - Role alternation in build_rag_messages (no leading assistant, no consecutive identical roles)
  - Binary document_processor rejects .doc/.xls and corrupt .pdf without UTF-8 garbage fallback
  - OpenRouter model map uses valid Claude 3.5 slugs & maps legacy Gemini 2.5 models
  - JWT missing `tv` claim rejected by get_current_user (401)
"""
import asyncio
import uuid
from unittest.mock import patch

from jose import jwt

from app.api.v1.chat import _verify_origin_whitelist
from app.core.config import settings
from app.core.deps import get_current_user
from app.models.user import User, UserRole
from app.services.document_processor import extract_text_from_file
from app.services.rag_service import OPENROUTER_MODEL_MAP, build_rag_messages


def test_origin_whitelist_hardening():
    with patch("app.api.v1.chat.settings.APP_ENV", "production"):
        assert _verify_origin_whitelist("https://shop.example.com", None, "https://shop.example.com/") is True
        # Userinfo bypass MUST be rejected
        assert _verify_origin_whitelist("https://shop.example.com:443@evil.com", None, "https://shop.example.com/") is False
        # HTTP downgrade when HTTPS is whitelisted MUST be rejected
        assert _verify_origin_whitelist("http://shop.example.com", None, "https://shop.example.com/") is False
        assert _verify_origin_whitelist("https://evil.com", None, "https://shop.example.com/") is False
    print("[PASS] P1-BE-4: Origin whitelist blocks userinfo bypass & scheme downgrade")


def test_role_alternation_normalization():
    history = [
        {"role": "assistant", "content": "Leading assistant should be dropped"},
        {"role": "user", "content": "Msg 1"},
        {"role": "user", "content": "Msg 2"},
        {"role": "assistant", "content": "Reply 1"},
        {"role": "assistant", "content": "Reply 2"},
        {"role": "user", "content": "Unanswered user turn"},
    ]
    _, msgs = build_rag_messages("ShopABC", "Final question", [], chat_history=history)
    assert msgs[0]["role"] == "user", msgs
    for i in range(1, len(msgs)):
        assert msgs[i]["role"] != msgs[i - 1]["role"], f"Consecutive same roles at {i}: {msgs}"
    assert "Final question" in msgs[-1]["content"]
    assert "Unanswered user turn" in msgs[-1]["content"]
    print("[PASS] P1-BE-12: build_rag_messages enforces strict user/assistant alternation")


def test_binary_garbage_rejected():
    for fname, data in [
        ("old.doc", b"\xd0\xcf\x11\xe0legacy binary doc"),
        ("old.xls", b"\xd0\xcf\x11\xe0legacy binary xls"),
        ("corrupt.pdf", b"not a real pdf binary garbage %%%%"),
        ("corrupt.docx", b"PK\x03\x04corrupted zip payload"),
        ("script.exe", b"MZ\x90\x00binary executable"),
    ]:
        try:
            extract_text_from_file(fname, data)
            raise AssertionError(f"Expected ValueError for {fname}")
        except ValueError:
            pass
    assert extract_text_from_file("ok.txt", b"Xin chao Syragent") == "Xin chao Syragent"
    print("[PASS] P1-BE-8: Corrupt binaries & unsupported extensions rejected cleanly")


def test_openrouter_model_map():
    assert OPENROUTER_MODEL_MAP["claude-3-5-sonnet-latest"] == "anthropic/claude-3.5-sonnet"
    assert OPENROUTER_MODEL_MAP["claude-3-5-haiku-latest"] == "anthropic/claude-3.5-haiku"
    assert OPENROUTER_MODEL_MAP["models/gemini-2.5-pro"] == "google/gemini-3.1-pro-preview"
    print("[PASS] P1-BE-2: OpenRouter model map slugs verified")


async def test_jwt_missing_tv_rejected():
    uid = uuid.uuid4()
    token_without_tv = jwt.encode(
        {"sub": str(uid), "exp": 9999999999},
        settings.SECRET_KEY,
        algorithm=settings.ALGORITHM,
    )

    fake_user = User(
        id=uid,
        company_id=uuid.uuid4(),
        email="u@example.com",
        hashed_password="x",
        role=UserRole.SUPER_ADMIN,
        is_active=True,
        token_version=1,
    )

    class _Res:
        def scalar_one_or_none(self):
            return fake_user

    class _DB:
        async def execute(self, _stmt):
            return _Res()

    try:
        await get_current_user(token=token_without_tv, db=_DB())
        raise AssertionError("Expected 401 when tv claim is missing")
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 401
    print("[PASS] P1-BE-9: JWT missing `tv` claim rejected with 401")


if __name__ == "__main__":
    test_origin_whitelist_hardening()
    test_role_alternation_normalization()
    test_binary_garbage_rejected()
    test_openrouter_model_map()
    asyncio.run(test_jwt_missing_tv_rejected())
    print("[ALL P1 BACKEND TESTS PASS]")
