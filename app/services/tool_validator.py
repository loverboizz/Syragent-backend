"""
Tool Validator Service.

Handles:
  1. URL validation & Anti-SSRF protection:
       - Requires valid http:// or https:// scheme and hostname
       - Blocks Cloud Metadata endpoints (169.254.169.254, metadata.google.internal) ALWAYS
       - In production (`APP_ENV != 'development'`), blocks loopback & private RFC1918/link-local IPs
         except Syragent's built-in internal `/api/v1/sandbox/` fast-path
       - In development, permits localhost & private IPs for local testing/on-premise dev
  2. JSON Schema validation: Ensures LLM-generated arguments conform to the tool's schema.
  3. Payload truncation: Ensures return payloads do not exceed 4KB to protect LLM context windows.
"""

import ipaddress
import json
from typing import Any
from urllib.parse import urlsplit

import jsonschema

from app.core.config import settings

BLOCKED_METADATA_HOSTS = {
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.goog",
    "100.100.100.200",
}


def validate_endpoint_url(
    url: str,
    *,
    allow_private_override: bool | None = None,
) -> tuple[bool, str | None]:
    """
    Validate that the endpoint URL is a syntactically valid HTTP/HTTPS URL
    and enforce Anti-SSRF guardrails.
    """
    if not url or not isinstance(url, str):
        return False, "URL không được để trống."

    url = url.strip()
    try:
        parts = urlsplit(url)
    except Exception as e:
        return False, f"Định dạng URL không hợp lệ: {str(e)}"

    if parts.scheme.lower() not in ("http", "https"):
        return False, f"Giao thức URL phải là http:// hoặc https:// (hiện tại: '{parts.scheme}')."

    hostname = (parts.hostname or "").strip().lower()
    if not hostname:
        return False, "URL thiếu tên miền (hostname) hoặc địa chỉ IP."

    # Always block cloud instance metadata endpoints (even in development)
    if hostname in BLOCKED_METADATA_HOSTS:
        return False, "URL bị chặn vì trỏ tới địa chỉ Cloud Metadata nội bộ (SSRF protection)."

    allow_private = settings.is_development if allow_private_override is None else allow_private_override

    # Allow Syragent's built-in sandbox fast-path regardless of environment
    if "/api/v1/sandbox/" in (parts.path or ""):
        return True, None

    if not allow_private:
        if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".internal"):
            return False, "Không cho phép gọi địa chỉ localhost/nội bộ ở môi trường Production (SSRF protection)."
        try:
            ip_obj = ipaddress.ip_address(hostname)
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            ):
                return False, f"Địa chỉ IP nội bộ '{hostname}' bị chặn ở môi trường Production (SSRF protection)."
        except ValueError:
            # Domain name (not a raw IP literal) — allowed
            pass

    return True, None


def validate_arguments(
    parameters_schema: dict[str, Any] | None,
    arguments: dict[str, Any] | None,
) -> tuple[bool, str | None]:
    """
    Validate LLM-generated arguments against the tool's JSON Schema.

    Returns:
      (True, None) if arguments are valid.
      (False, error_message) if invalid, suitable for LLM self-correction feedback.
    """
    if not parameters_schema:
        return True, None

    args = arguments or {}

    try:
        jsonschema.validate(instance=args, schema=parameters_schema)
        return True, None
    except jsonschema.exceptions.ValidationError as e:
        field = ".".join(str(p) for p in e.absolute_path) or (
            e.validator_value if e.validator == "required" else "payload"
        )
        msg = f"Lỗi tham số đầu vào '{field}': {e.message}"
        return False, msg
    except Exception as e:
        return False, f"Lỗi kiểm tra JSON Schema: {str(e)}"


def truncate_payload(data: Any, max_bytes: int = 4096) -> Any:
    """
    Safely truncate oversized responses (Pillar 5B: 4KB Payload Cap).
    - If data is a list, keeps the first 5 elements and annotates truncation.
    - If stringified JSON exceeds max_bytes, truncates text to protect LLM context window.
    """
    if data is None:
        return None

    if isinstance(data, list) and len(data) > 5:
        data = {
            "items": data[:5],
            "_truncated": f"Đã thu gọn danh sách (chỉ hiển thị 5/{len(data)} bản ghi để tối ưu bộ nhớ)",
        }

    try:
        raw_json = json.dumps(data, ensure_ascii=False)
        if len(raw_json.encode("utf-8")) > max_bytes:
            truncated_text = raw_json[:max_bytes]
            return {
                "_raw_snippet": truncated_text,
                "_truncated": True,
                "_warning": f"Dữ liệu phản hồi vượt quá {max_bytes} bytes và đã được tự động cắt ngắn.",
            }
    except Exception:
        pass

    return data
