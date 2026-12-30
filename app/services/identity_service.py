"""
Enterprise End-User Identity Verification & Outbound Tool HMAC Signing Service.

Provides zero-trust identity handoff between an enterprise host website and Syragent:
  1. Per-service rotatable `identity_secret` (Fernet-encrypted at rest).
  2. Strict HS256 JWT verification requiring `sub` (user_id) and `exp`.
  3. Deterministic session key scoping (`ext_user:<sub_id>`) for cross-device history.
  4. Server-side outbound HMAC-SHA256 signing (`X-Syragent-Signature`) & safe
     runtime context formatting (kept completely separate from RAG retrieval queries).
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets
import time
from typing import Any

from jose import JWTError, jwt
from jose.exceptions import ExpiredSignatureError

from app.core.security import decrypt_api_key, encrypt_api_key

IDENTITY_JWT_ALGORITHM = "HS256"
IDENTITY_SECRET_PREFIX = "syr_id_"
MAX_CLAIM_LEN = 128
MAX_METADATA_KEYS = 8
MAX_METADATA_VAL_LEN = 80


class IdentityVerificationError(ValueError):
    """Raised when an enterprise identity JWT is malformed, invalid, or expired."""

    code = "identity_invalid"


class IdentityTokenExpiredError(IdentityVerificationError):
    """Raised when the JWT signature is valid but its `exp` claim has passed."""

    code = "identity_expired"


@dataclass(frozen=True)
class VerifiedEndUser:
    """Verified enterprise end-user extracted from a signed HS256 JWT."""

    user_id: str
    email: str | None = None
    name: str | None = None
    role: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)

    @property
    def session_visitor_key(self) -> str:
        """Canonical session key isolating history per verified end-user across devices."""
        return f"ext_user:{self.user_id}"[:100]


def generate_identity_secret() -> str:
    """Generate a high-entropy 256-bit per-service identity signing secret."""
    return f"{IDENTITY_SECRET_PREFIX}{secrets.token_urlsafe(32)}"


def encrypt_identity_secret(plain_secret: str) -> str:
    """Encrypt a per-service identity secret with Fernet before DB persistence."""
    return encrypt_api_key(plain_secret)


def decrypt_identity_secret(encrypted_secret: str | None) -> str | None:
    """Decrypt a stored Fernet ciphertext back into the plaintext signing secret."""
    if not encrypted_secret:
        return None
    try:
        return decrypt_api_key(encrypted_secret)
    except Exception:
        return None


def _clean_claim(val: Any, max_len: int = MAX_CLAIM_LEN) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    # Strip control characters / newlines to prevent header or prompt injection
    s = " ".join(s.replace("\r", " ").replace("\n", " ").split())
    return s[:max_len] if s else None


def sign_enterprise_identity_token(
    secret: str,
    user_id: str,
    *,
    email: str | None = None,
    name: str | None = None,
    role: str | None = None,
    metadata: dict[str, Any] | None = None,
    expires_in_seconds: int = 3600,
) -> str:
    """Helper to sign an HS256 enterprise identity JWT (used in tests & reference snippets)."""
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": str(user_id).strip(),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=expires_in_seconds)).timestamp()),
    }
    if email:
        payload["email"] = email
    if name:
        payload["name"] = name
    if role:
        payload["role"] = role
    if metadata:
        payload["metadata"] = metadata
    return jwt.encode(payload, secret, algorithm=IDENTITY_JWT_ALGORITHM)


def verify_enterprise_identity_token(token: str, secret: str) -> VerifiedEndUser:
    """
    Verify an HS256 JWT signed with the service's `identity_secret`.
    Requires non-empty `sub` and valid non-expired `exp` claim.
    """
    if not token or not token.strip():
        raise IdentityVerificationError("Identity token không được để trống.")
    if not secret:
        raise IdentityVerificationError("Dịch vụ chưa cấu hình khóa xác thực Identity Secret.")

    try:
        claims = jwt.decode(
            token.strip(),
            secret,
            algorithms=[IDENTITY_JWT_ALGORITHM],
            options={
                "require_exp": True,
                "require_sub": True,
                "verify_aud": False,
            },
        )
    except ExpiredSignatureError as exc:
        raise IdentityTokenExpiredError("Identity token đã hết hạn (exp). Hãy cấp token mới.") from exc
    except JWTError as exc:
        raise IdentityVerificationError(f"Identity token không hợp lệ: {exc}") from exc

    user_id = _clean_claim(claims.get("sub"), max_len=90)
    if not user_id:
        raise IdentityVerificationError("Identity token thiếu trường 'sub' (user_id) hợp lệ.")

    email = _clean_claim(claims.get("email"), max_len=255)
    name = _clean_claim(claims.get("name"), max_len=255)
    role = _clean_claim(claims.get("role"), max_len=64)

    safe_meta: dict[str, str] = {}
    raw_meta = claims.get("metadata")
    if isinstance(raw_meta, dict):
        for k, v in list(raw_meta.items())[:MAX_METADATA_KEYS]:
            ck = _clean_claim(k, max_len=40)
            cv = _clean_claim(v, max_len=MAX_METADATA_VAL_LEN)
            if ck and cv is not None:
                safe_meta[ck] = cv

    return VerifiedEndUser(
        user_id=user_id,
        email=email,
        name=name,
        role=role,
        metadata=safe_meta,
    )


def compute_outbound_tool_signature(
    secret: str,
    timestamp: str,
    user_id: str,
    body_bytes: bytes = b"",
) -> str:
    """
    Compute HMAC-SHA256 signature over `"{timestamp}.{user_id}." + body_bytes`
    so the enterprise API can verify requests genuinely originated from Syragent
    for that exact end-user.
    """
    prefix = f"{timestamp}.{user_id}.".encode("utf-8")
    digest = hmac.new(
        secret.encode("utf-8"),
        prefix + (body_bytes or b""),
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


def sign_outbound_tool_headers(
    secret: str | None,
    user: VerifiedEndUser,
    body_bytes: bytes = b"",
    *,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build verified end-user headers + HMAC signature for outbound Action Gateway calls."""
    ts = str(int(timestamp if timestamp is not None else time.time()))
    headers: dict[str, str] = {
        "X-Syragent-User-Id": user.user_id,
        "X-Syragent-Timestamp": ts,
    }
    if user.email:
        headers["X-Syragent-User-Email"] = user.email
    if user.role:
        headers["X-Syragent-User-Role"] = user.role
    if secret:
        headers["X-Syragent-Signature"] = compute_outbound_tool_signature(
            secret=secret,
            timestamp=ts,
            user_id=user.user_id,
            body_bytes=body_bytes,
        )
    return headers


def verify_outbound_tool_signature(
    secret: str,
    timestamp: str,
    user_id: str,
    signature: str,
    body_bytes: bytes = b"",
    *,
    max_skew_seconds: int = 300,
    now_ts: int | None = None,
) -> bool:
    """Reference verifier for enterprise APIs validating Syragent outbound tool calls."""
    try:
        ts_int = int(timestamp)
    except (TypeError, ValueError):
        return False
    ref_now = int(now_ts if now_ts is not None else time.time())
    if abs(ref_now - ts_int) > max_skew_seconds:
        return False
    expected = compute_outbound_tool_signature(secret, timestamp, user_id, body_bytes)
    return hmac.compare_digest(expected, signature or "")


def _escape_ctx_val(val: str) -> str:
    """Neutralize prompt-delimiter brackets & quotes in runtime user claims."""
    return (
        val.replace("[", "(")
        .replace("]", ")")
        .replace("'", "`")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def format_verified_user_runtime_context(user: VerifiedEndUser) -> str:
    """
    Format concise verified end-user profile for LLM runtime_context
    (kept strictly outside RAG query embedding and static system_instruction).
    """
    parts = [f"ID='{_escape_ctx_val(user.user_id)}'"]
    if user.name:
        parts.append(f"Tên='{_escape_ctx_val(user.name)}'")
    if user.email:
        parts.append(f"Email='{_escape_ctx_val(user.email)}'")
    if user.role:
        parts.append(f"Vai trò='{_escape_ctx_val(user.role)}'")
    if user.metadata:
        meta_str = ", ".join(
            f"{_escape_ctx_val(k)}={_escape_ctx_val(v)}"
            for k, v in user.metadata.items()
        )
        parts.append(f"Thuộc tính=({meta_str})")
    return (
        "[NGƯỜI DÙNG ĐÃ XÁC THỰC TRÊN HỆ THỐNG DOANH NGHIỆP: "
        + "; ".join(parts)
        + ". Hãy xưng hô phù hợp và chỉ sử dụng dữ liệu trả về từ công cụ cho người dùng này.]"
    )


def inspect_enterprise_identity_token(token: str, secret: str | None) -> dict[str, Any]:
    """
    Stateless diagnostics for the admin "Verify token" tool. Never stores or logs the token.
    Returns {valid, code, message, claims, expires_in_seconds}.
    """
    result: dict[str, Any] = {
        "valid": False,
        "code": "identity_invalid",
        "message": "",
        "claims": None,
        "expires_in_seconds": None,
    }
    raw = (token or "").strip()
    if not raw:
        result["message"] = "Vui lòng dán identity token cần kiểm tra."
        return result
    if raw.count(".") != 2:
        result["message"] = "Chuỗi không đúng định dạng JWT (cần 3 phần ngăn cách bởi dấu chấm)."
        return result
    if not secret:
        result["message"] = "Dịch vụ chưa có Identity Secret."
        return result

    try:
        user = verify_enterprise_identity_token(raw, secret)
    except IdentityTokenExpiredError as exc:
        result.update(code=exc.code, message=str(exc))
        try:
            exp = jwt.get_unverified_claims(raw).get("exp")
            if isinstance(exp, (int, float)):
                result["expires_in_seconds"] = int(exp - time.time())
        except JWTError:
            pass
        return result
    except IdentityVerificationError as exc:
        msg = str(exc)
        low = msg.lower()
        if "signature" in low:
            msg = "Sai chữ ký: token không được ký bằng Identity Secret của dịch vụ này (kiểm tra biến môi trường hoặc đã rotate secret?)."
        elif "exp" in low or "sub" in low:
            msg = f"Thiếu claim bắt buộc ('sub' và 'exp'): {exc}"
        result.update(code=exc.code, message=msg)
        return result

    exp = jwt.get_unverified_claims(raw).get("exp")
    result.update(
        valid=True,
        code="ok",
        message="Token hợp lệ.",
        claims={
            "sub": user.user_id,
            "name": user.name,
            "email": user.email,
            "role": user.role,
        },
        expires_in_seconds=int(exp - time.time()) if isinstance(exp, (int, float)) else None,
    )
    return result
