"""
PayOS REST API v2 Client & HMAC-SHA256 Signature Utilities.

Official PayOS v2 spec:
  - Base URL: https://api-merchant.payos.vn
  - Auth headers: `x-client-id`, `x-api-key`
  - Create Payment Link signature: HMAC-SHA256(checksum_key,
      "amount=...&cancelUrl=...&description=...&orderCode=...&returnUrl=...")
  - Webhook signature: HMAC-SHA256(checksum_key, alphabetically sorted `key=value`
      joined by `&` over the `data` object, mapping None/null -> "")
"""

import hashlib
import hmac
import json
from typing import Any

import httpx

PAYOS_API_BASE = "https://api-merchant.payos.vn"
PAYOS_TIMEOUT_SECONDS = 15.0


class PayOSError(RuntimeError):
    """Raised when PayOS API returns an error or network failure occurs."""

    def __init__(self, message: str, code: str | None = None, status_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _serialize_payos_value(value: Any) -> str:
    """Serialize a PayOS field value consistently for HMAC data strings."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return str(value)


def sign_payment_request(
    *,
    amount: int,
    cancel_url: str,
    description: str,
    order_code: int,
    return_url: str,
    checksum_key: str,
) -> str:
    """Compute PayOS v2 create-payment-request HMAC-SHA256 hex signature."""
    data_str = (
        f"amount={int(amount)}"
        f"&cancelUrl={cancel_url}"
        f"&description={description}"
        f"&orderCode={int(order_code)}"
        f"&returnUrl={return_url}"
    )
    return hmac.new(
        checksum_key.encode("utf-8"),
        data_str.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def compute_webhook_signature(data: dict[str, Any], checksum_key: str) -> str:
    """Compute expected PayOS webhook HMAC-SHA256 signature over sorted `data` keys."""
    parts = [
        f"{key}={_serialize_payos_value(data[key])}"
        for key in sorted(data.keys())
    ]
    data_str = "&".join(parts)
    return hmac.new(
        checksum_key.encode("utf-8"),
        data_str.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_webhook_signature(
    data: dict[str, Any] | None,
    signature: str | None,
    checksum_key: str,
) -> bool:
    """Constant-time verification of PayOS webhook signature."""
    if not checksum_key or not isinstance(data, dict) or not signature:
        return False
    expected = compute_webhook_signature(data, checksum_key)
    return hmac.compare_digest(expected.lower(), str(signature).strip().lower())


def _auth_headers(client_id: str, api_key: str) -> dict[str, str]:
    return {
        "x-client-id": client_id,
        "x-api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


async def create_payment_link(
    *,
    client_id: str,
    api_key: str,
    checksum_key: str,
    order_code: int,
    amount: int,
    description: str,
    return_url: str,
    cancel_url: str,
    expired_at: int | None = None,
    items: list[dict[str, Any]] | None = None,
    buyer_name: str | None = None,
    buyer_email: str | None = None,
) -> dict[str, Any]:
    """Call POST /v2/payment-requests to create a hosted PayOS checkout & VietQR payload."""
    # PayOS description limit for non-linked bank accounts is 25 chars (keep <= 25 safely)
    safe_desc = (description or f"SYRAGENT {order_code}").strip()[:25]
    signature = sign_payment_request(
        amount=amount,
        cancel_url=cancel_url,
        description=safe_desc,
        order_code=order_code,
        return_url=return_url,
        checksum_key=checksum_key,
    )

    payload: dict[str, Any] = {
        "orderCode": int(order_code),
        "amount": int(amount),
        "description": safe_desc,
        "cancelUrl": cancel_url,
        "returnUrl": return_url,
        "signature": signature,
    }
    if expired_at is not None:
        payload["expiredAt"] = int(expired_at)
    if items:
        payload["items"] = items
    if buyer_name:
        payload["buyerName"] = buyer_name[:120]
    if buyer_email:
        payload["buyerEmail"] = buyer_email[:120]

    try:
        async with httpx.AsyncClient(timeout=PAYOS_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                f"{PAYOS_API_BASE}/v2/payment-requests",
                headers=_auth_headers(client_id, api_key),
                json=payload,
            )
    except httpx.RequestError as exc:
        raise PayOSError(f"Không thể kết nối đến máy chủ PayOS: {exc}") from exc

    try:
        body = resp.json()
    except ValueError as exc:
        raise PayOSError(
            f"PayOS trả về phản hồi không hợp lệ (HTTP {resp.status_code}).",
            status_code=resp.status_code,
        ) from exc

    if resp.status_code >= 400 or str(body.get("code", "")) != "00" or not body.get("data"):
        desc = body.get("desc") or body.get("message") or f"HTTP {resp.status_code}"
        raise PayOSError(
            f"PayOS từ chối tạo link thanh toán: {desc}",
            code=str(body.get("code", "")),
            status_code=resp.status_code,
        )
    return body["data"]


async def get_payment_link_info(
    *,
    client_id: str,
    api_key: str,
    order_code: int,
) -> dict[str, Any]:
    """Query GET /v2/payment-requests/{orderCode} for authoritative payment status."""
    try:
        async with httpx.AsyncClient(timeout=PAYOS_TIMEOUT_SECONDS) as client:
            resp = await client.get(
                f"{PAYOS_API_BASE}/v2/payment-requests/{int(order_code)}",
                headers=_auth_headers(client_id, api_key),
            )
    except httpx.RequestError as exc:
        raise PayOSError(f"Không thể kiểm tra trạng thái đơn hàng trên PayOS: {exc}") from exc

    try:
        body = resp.json()
    except ValueError as exc:
        raise PayOSError(
            f"PayOS trả về phản hồi không hợp lệ (HTTP {resp.status_code}).",
            status_code=resp.status_code,
        ) from exc

    if resp.status_code >= 400 or str(body.get("code", "")) != "00" or not body.get("data"):
        desc = body.get("desc") or body.get("message") or f"HTTP {resp.status_code}"
        raise PayOSError(
            f"Không thể lấy thông tin đơn hàng từ PayOS: {desc}",
            code=str(body.get("code", "")),
            status_code=resp.status_code,
        )
    return body["data"]


async def cancel_payment_link(
    *,
    client_id: str,
    api_key: str,
    order_code: int,
    reason: str = "Khách hàng hủy đơn thanh toán",
) -> dict[str, Any]:
    """Cancel an unpaid PayOS payment link via POST /v2/payment-requests/{orderCode}/cancel."""
    try:
        async with httpx.AsyncClient(timeout=PAYOS_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                f"{PAYOS_API_BASE}/v2/payment-requests/{int(order_code)}/cancel",
                headers=_auth_headers(client_id, api_key),
                json={"cancellationReason": reason[:200]},
            )
    except httpx.RequestError as exc:
        raise PayOSError(f"Không thể hủy link thanh toán trên PayOS: {exc}") from exc

    try:
        body = resp.json()
    except ValueError:
        return {}

    if resp.status_code >= 400 and str(body.get("code", "")) != "00":
        desc = body.get("desc") or body.get("message") or f"HTTP {resp.status_code}"
        raise PayOSError(
            f"Không thể hủy đơn hàng trên PayOS: {desc}",
            code=str(body.get("code", "")),
            status_code=resp.status_code,
        )
    return body.get("data") or {}
