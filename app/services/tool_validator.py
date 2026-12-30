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
import re
import socket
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

_BLOCKED_METADATA_IPS = {
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("100.100.100.200"),
}

# Detect obfuscated numeric/hex/octal/shorthand IPv4 literals (e.g. 2852039166, 0x7f000001, 127.1)
_OBFUSCATED_IPV4_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|0[0-7]+|\d+)(?:\.(?:0[xX][0-9a-fA-F]+|0[0-7]+|\d+)){0,3}$")


def _parse_ip_literal(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse standard IPv4/IPv6 or obfuscated IPv4 literals (integer/hex/octal/short)."""
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        pass

    if _OBFUSCATED_IPV4_RE.match(hostname):
        try:
            packed = socket.inet_aton(hostname)
            return ipaddress.IPv4Address(packed)
        except OSError:
            pass
    return None


def _is_metadata_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip_obj in _BLOCKED_METADATA_IPS:
        return True
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None and mapped in _BLOCKED_METADATA_IPS:
        return True
    return False


def _is_globally_routable_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Strictly require globally routable IP (blocks RFC1918, loopback, link-local, CGNAT 100.64/10, IPv4-mapped)."""
    if _is_metadata_ip(ip_obj):
        return False
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        return mapped.is_global and not (
            mapped.is_private
            or mapped.is_loopback
            or mapped.is_link_local
            or mapped.is_multicast
            or mapped.is_reserved
            or mapped.is_unspecified
        )
    return ip_obj.is_global and not (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_endpoint_url(
    url: str,
    *,
    allow_private_override: bool | None = None,
    resolve_dns: bool = True,
) -> tuple[bool, str | None]:
    """
    Validate that the endpoint URL is a syntactically valid HTTP/HTTPS URL
    and enforce Anti-SSRF guardrails:
      - Rejects userinfo (`user:pass@host`) and placeholders in scheme/host/port
      - Always blocks Cloud Metadata endpoints (including trailing dot & IPv4-mapped IPv6)
      - In production (`APP_ENV != 'development'`), blocks localhost, `.internal`, `.local`,
        obfuscated IPv4 literals, non-global IPs (including CGNAT 100.64.0.0/10),
        and hostnames whose DNS records resolve to non-global IPs.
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

    if parts.username is not None or parts.password is not None:
        return False, "URL không được chứa thông tin xác thực dạng user:pass@host (SSRF protection)."

    if "{" in (parts.netloc or "") or "}" in (parts.netloc or ""):
        return False, "Không được đặt biến động ({...}) trong tên miền hoặc cổng URL (SSRF protection)."

    hostname = (parts.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return False, "URL thiếu tên miền (hostname) hoặc địa chỉ IP."

    # Always block cloud instance metadata endpoints (even in development)
    if hostname in BLOCKED_METADATA_HOSTS:
        return False, "URL bị chặn vì trỏ tới địa chỉ Cloud Metadata nội bộ (SSRF protection)."

    ip_obj = _parse_ip_literal(hostname)
    if ip_obj is not None and _is_metadata_ip(ip_obj):
        return False, "URL bị chặn vì trỏ tới địa chỉ Cloud Metadata nội bộ (SSRF protection)."

    allow_private = settings.is_development if allow_private_override is None else allow_private_override

    if not allow_private:
        if (
            hostname in ("localhost", "localhost.localdomain")
            or hostname.endswith(".internal")
            or hostname.endswith(".local")
        ):
            return False, "Không cho phép gọi địa chỉ localhost/nội bộ ở môi trường Production (SSRF protection)."

        if ip_obj is not None:
            if not _is_globally_routable_ip(ip_obj):
                return False, f"Địa chỉ IP nội bộ '{hostname}' bị chặn ở môi trường Production (SSRF protection)."
        elif resolve_dns:
            try:
                infos = socket.getaddrinfo(hostname, parts.port or (443 if parts.scheme.lower() == "https" else 80), type=socket.SOCK_STREAM)
                for info in infos:
                    resolved = ipaddress.ip_address(info[4][0])
                    if not _is_globally_routable_ip(resolved):
                        return False, f"Tên miền '{hostname}' phân giải về địa chỉ IP nội bộ bị chặn (SSRF protection)."
            except socket.gaierror:
                # Non-resolvable host will fail safely at connect time or is a mocked domain in tests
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
        raw_bytes = raw_json.encode("utf-8")
        if len(raw_bytes) > max_bytes:
            truncated_text = raw_bytes[:max_bytes].decode("utf-8", errors="ignore")
            return {
                "_raw_snippet": truncated_text,
                "_truncated": True,
                "_warning": f"Dữ liệu phản hồi vượt quá {max_bytes} bytes và đã được tự động cắt ngắn.",
            }
    except Exception:
        pass

    return data
