"""
Tool Executor Service (Stateless Action Gateway).

Executes outbound HTTP requests to enterprise endpoints on behalf of the AI Agent.
Enforces:
  - 6.0s Hard Timeout (Pillar 5A)
  - 4KB Payload Cap & truncation (Pillar 5B)
  - URL path parameter interpolation (e.g. /orders/{order_id})
  - Fernet header decryption
  - Structured error handling (Timeout, 404, 500)
"""

import json
import time
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit
import httpx

from app.core.security import decrypt_headers
from app.models.agent_tool import AgentTool, HttpMethod
from app.services.identity_service import VerifiedEndUser, sign_outbound_tool_headers
from app.services.tool_validator import truncate_payload, validate_endpoint_url

_IDENTITY_PLACEHOLDERS = ("{{$user_id}}", "{{$user_email}}", "{{$user_role}}")


def _contains_identity_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        return any(tok in value for tok in _IDENTITY_PLACEHOLDERS)
    if isinstance(value, dict):
        return any(_contains_identity_placeholder(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_identity_placeholder(v) for v in value)
    return False


def _replace_identity_placeholders(value: Any, user: VerifiedEndUser, *, url_encode: bool = False) -> Any:
    def _val(raw: str | None) -> str:
        s = raw or ""
        return quote(s, safe="") if url_encode else s

    if isinstance(value, str):
        return (
            value.replace("{{$user_id}}", _val(user.user_id))
            .replace("{{$user_email}}", _val(user.email))
            .replace("{{$user_role}}", _val(user.role))
        )
    if isinstance(value, dict):
        return {k: _replace_identity_placeholders(v, user, url_encode=url_encode) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_identity_placeholders(v, user, url_encode=url_encode) for v in value]
    return value


async def execute_tool(
    tool: AgentTool,
    arguments: dict[str, Any],
    timeout: float = 6.0,
    *,
    verified_user: VerifiedEndUser | None = None,
    identity_secret: str | None = None,
    service_code: str | None = None,
    company_id: Any = None,
) -> dict[str, Any]:
    """
    Execute an enterprise API tool with given arguments.

    Returns a standardized dictionary:
      {
          "success": bool,
          "status_code": int | None,
          "data": Any,
          "latency_ms": float,
          "error": str | None,
      }
    """
    start_time = time.perf_counter()
    args = dict(arguments or {})

    # 1. Decrypt headers if configured
    headers = {}
    if tool.encrypted_headers:
        try:
            headers = decrypt_headers(tool.encrypted_headers)
        except Exception as e:
            elapsed = round((time.perf_counter() - start_time) * 1000, 2)
            return {
                "success": False,
                "status_code": None,
                "data": None,
                "latency_ms": elapsed,
                "error": f"Không thể giải mã Auth Headers của Tool: {str(e)}",
            }

    # Ensure JSON accept header
    if "Accept" not in headers:
        headers["Accept"] = "application/json"

    # 2. Fast-path internal Syragent / Sandbox endpoints (strictly host-validated & tenant-scoped)
    raw_url = tool.endpoint_url or ""
    raw_parts = urlsplit(raw_url)
    raw_host = (raw_parts.hostname or "").strip().lower().rstrip(".")
    raw_path = raw_parts.path or ""
    _ALLOWED_SANDBOX_HOSTS = {"syragent-backend.onrender.com", "localhost", "127.0.0.1"}
    is_internal_sandbox = raw_host in _ALLOWED_SANDBOX_HOSTS and raw_path.startswith("/api/v1/sandbox/")
    is_internal_support = raw_host in _ALLOWED_SANDBOX_HOSTS and raw_path.startswith("/api/v1/support-tools/")

    if is_internal_support:
        is_platform_support = (service_code or "").strip().lower() == "syragent-agent"
        if not is_platform_support:
            elapsed = round((time.perf_counter() - start_time) * 1000, 2)
            return {
                "success": False,
                "status_code": 403,
                "data": None,
                "latency_ms": elapsed,
                "error": "Công cụ hỗ trợ nền tảng chỉ khả dụng cho trợ lý chính thức Syragent.",
            }

        needs_verified = (
            _contains_identity_placeholder(raw_url)
            or raw_path == "/api/v1/support-tools/my-account"
            or raw_path == "/api/v1/support-tools/my-billing"
            or raw_path.startswith("/api/v1/support-tools/diagnose/")
            or raw_path.startswith("/api/v1/support-tools/quality-report/")
        )
        if needs_verified and verified_user is None:
            elapsed = round((time.perf_counter() - start_time) * 1000, 2)
            return {
                "success": False,
                "status_code": 401,
                "data": None,
                "latency_ms": elapsed,
                "error": "Công cụ này yêu cầu người dùng đã đăng nhập tài khoản Syragent để xác thực danh tính. Hãy mời anh/chị đăng nhập Syragent Dashboard trước.",
            }

        try:
            from fastapi import HTTPException
            from app.core.database import async_session_factory
            from app.api.v1.support_tools import (
                GenerateToolJsonRequest,
                check_domain_whitelist_impl,
                diagnose_my_service_impl,
                estimate_monthly_ai_cost_impl,
                generate_tool_import_json_impl,
                get_integration_handoff_pack_impl,
                get_my_account_impl,
                get_my_billing_impl,
                get_service_quality_report_impl,
            )

            res_data = None
            verified_uid = verified_user.user_id if verified_user is not None else None

            if raw_path == "/api/v1/support-tools/estimate-cost":
                res_data = estimate_monthly_ai_cost_impl(
                    monthly_messages=int(args.get("monthly_messages", 5000)),
                    model_name=str(args.get("model_name", "models/gemini-3.6-flash")),
                    avg_tokens_per_message=int(args.get("avg_tokens_per_message", 1200)),
                )
            elif raw_path == "/api/v1/support-tools/my-account":
                async with async_session_factory() as db:
                    res_data = await get_my_account_impl(db=db, verified_user_id=verified_uid)
            elif raw_path.startswith("/api/v1/support-tools/diagnose/"):
                sc = str(args.get("service_code", "")).strip()
                async with async_session_factory() as db:
                    res_data = await diagnose_my_service_impl(
                        db=db,
                        verified_user_id=verified_uid,
                        service_code=sc,
                    )
            elif raw_path.startswith("/api/v1/support-tools/integration-pack/"):
                sc = str(args.get("service_code", "")).strip()
                lvl = int(args.get("level", 2))
                fw = str(args.get("framework", "html")).strip()
                async with async_session_factory() as db:
                    res_data = await get_integration_handoff_pack_impl(
                        db=db,
                        service_code=sc,
                        level=lvl,
                        framework=fw,
                        verified_user_id=verified_uid,
                    )
            elif raw_path.startswith("/api/v1/support-tools/check-whitelist/"):
                sc = str(args.get("service_code", "")).strip()
                web_url = str(args.get("website_url", "")).strip()
                async with async_session_factory() as db:
                    res_data = await check_domain_whitelist_impl(
                        db=db,
                        service_code=sc,
                        website_url=web_url,
                        verified_user_id=verified_uid,
                    )
            elif raw_path == "/api/v1/support-tools/generate-tool-json":
                req_obj = GenerateToolJsonRequest(
                    tool_name=str(args.get("tool_name", "custom_tool")),
                    business_api_url=str(args.get("business_api_url", "")),
                    http_method=str(args.get("http_method", "GET")),
                    description=str(args.get("description", "")),
                    requires_user_identity=bool(args.get("requires_user_identity", True)),
                    user_id_param_name=str(args.get("user_id_param_name", "customer_id")),
                    extra_params=args.get("extra_params") if isinstance(args.get("extra_params"), list) else [],
                )
                res_data = generate_tool_import_json_impl(req_obj)
            elif raw_path == "/api/v1/support-tools/my-billing":
                async with async_session_factory() as db:
                    res_data = await get_my_billing_impl(db=db, verified_user_id=verified_uid)
            elif raw_path.startswith("/api/v1/support-tools/quality-report/"):
                sc = str(args.get("service_code", "")).strip()
                days_val = int(args.get("days", 30))
                async with async_session_factory() as db:
                    res_data = await get_service_quality_report_impl(
                        db=db,
                        verified_user_id=verified_uid,
                        service_code=sc,
                        days=days_val,
                    )

            if res_data is not None:
                elapsed = round((time.perf_counter() - start_time) * 1000, 2)
                return {
                    "success": True,
                    "status_code": 200,
                    "data": truncate_payload(res_data, max_bytes=6144),
                    "latency_ms": elapsed,
                    "error": None,
                }
        except HTTPException as http_exc:
            elapsed = round((time.perf_counter() - start_time) * 1000, 2)
            return {
                "success": False,
                "status_code": http_exc.status_code,
                "data": http_exc.detail if isinstance(http_exc.detail, dict) else {"detail": str(http_exc.detail)},
                "latency_ms": elapsed,
                "error": str(http_exc.detail),
            }
        except Exception as exc:
            elapsed = round((time.perf_counter() - start_time) * 1000, 2)
            return {
                "success": False,
                "status_code": 500,
                "data": None,
                "latency_ms": elapsed,
                "error": f"Lỗi thực thi công cụ hỗ trợ: {exc}",
            }

    if is_internal_sandbox:
        try:
            from fastapi import HTTPException
            from app.core.database import async_session_factory
            from app.api.v1.sandbox_erp import (
                _syragent_account_lookup_impl,
                _syragent_diagnose_service_impl,
                _syragent_get_embed_code_impl,
                sandbox_lookup_order,
                sandbox_search_inventory,
                sandbox_create_ticket,
                CreateTicketPayload,
            )

            is_platform_support = (service_code or "").strip().lower() == "syragent-agent"
            scoped_company_id = None if is_platform_support else company_id

            res_data = None
            if raw_path.startswith("/api/v1/sandbox/syragent/"):
                # Cross-tenant DB diagnostic fast-path is ONLY allowed for platform support bot
                # (`syragent-agent`) or strictly scoped to the calling tenant's `company_id`.
                if not is_platform_support and scoped_company_id is None:
                    elapsed = round((time.perf_counter() - start_time) * 1000, 2)
                    return {
                        "success": False,
                        "status_code": 403,
                        "data": None,
                        "latency_ms": elapsed,
                        "error": "Không được phép truy cập công cụ chẩn đoán nội bộ ngoài phạm vi doanh nghiệp.",
                    }
                if raw_path == "/api/v1/sandbox/syragent/account-lookup":
                    kw = str(args.get("keyword", "")).strip()
                    async with async_session_factory() as db:
                        res_data = await _syragent_account_lookup_impl(db=db, keyword=kw, company_id=scoped_company_id)
                elif raw_path.startswith("/api/v1/sandbox/syragent/diagnose/"):
                    sc = str(args.get("service_code", "")).strip()
                    async with async_session_factory() as db:
                        res_data = await _syragent_diagnose_service_impl(db=db, service_code=sc, company_id=scoped_company_id)
                elif raw_path.startswith("/api/v1/sandbox/syragent/embed-code/"):
                    sc = str(args.get("service_code", "")).strip()
                    async with async_session_factory() as db:
                        res_data = await _syragent_get_embed_code_impl(db=db, service_code=sc, company_id=scoped_company_id)
            elif raw_path.startswith("/api/v1/sandbox/orders/"):
                oid = str(args.get("order_id", "")).strip()
                res_data = await sandbox_lookup_order(order_id=oid)
            elif raw_path == "/api/v1/sandbox/inventory/search":
                pname = str(args.get("product_name", "")).strip()
                res_data = await sandbox_search_inventory(product_name=pname)
            elif raw_path == "/api/v1/sandbox/tickets/create":
                res_data = await sandbox_create_ticket(
                    CreateTicketPayload(
                        order_id=str(args.get("order_id", "")),
                        customer_phone=str(args.get("customer_phone", "0901234567")),
                        reason=str(args.get("reason", "")),
                    )
                )

            if res_data is not None:
                elapsed = round((time.perf_counter() - start_time) * 1000, 2)
                return {
                    "success": True,
                    "status_code": 200,
                    "data": truncate_payload(res_data, max_bytes=4096),
                    "latency_ms": elapsed,
                    "error": None,
                }
        except HTTPException as http_exc:
            elapsed = round((time.perf_counter() - start_time) * 1000, 2)
            return {
                "success": False,
                "status_code": http_exc.status_code,
                "data": http_exc.detail if isinstance(http_exc.detail, dict) else {"detail": str(http_exc.detail)},
                "latency_ms": elapsed,
                "error": str(http_exc.detail),
            }
        except Exception:
            # Fall back to standard HTTP execution below (subject to full SSRF checks)
            pass

    # 3. Validate outbound endpoint URL (defense-in-depth Anti-SSRF) & resolve Zero-Trust identity variables
    endpoint_url = tool.endpoint_url or ""
    url_ok, url_err = validate_endpoint_url(endpoint_url)
    if not url_ok:
        elapsed = round((time.perf_counter() - start_time) * 1000, 2)
        return {
            "success": False,
            "status_code": 403,
            "data": None,
            "latency_ms": elapsed,
            "error": url_err or "URL công cụ không hợp lệ.",
        }

    needs_verified_user = _contains_identity_placeholder(endpoint_url) or _contains_identity_placeholder(args)
    if needs_verified_user and verified_user is None:
        elapsed = round((time.perf_counter() - start_time) * 1000, 2)
        return {
            "success": False,
            "status_code": 401,
            "data": None,
            "latency_ms": elapsed,
            "error": "Công cụ này yêu cầu người dùng đã đăng nhập xác thực danh tính trên hệ thống doanh nghiệp. Hãy mời khách hàng đăng nhập trước.",
        }

    # Server-side substitution of {{$user_id}}, {{$user_email}}, {{$user_role}} BEFORE LLM argument interpolation
    if verified_user is not None:
        # Anti-IDOR: drop any LLM-supplied argument whose name collides with an identity-bound
        # query parameter (e.g. ?customer_id={{$user_id}}), otherwise GET would send it twice.
        for q_key, q_val in parse_qsl(urlsplit(endpoint_url).query, keep_blank_values=True):
            if _contains_identity_placeholder(q_val):
                args.pop(q_key, None)
        endpoint_url = _replace_identity_placeholders(endpoint_url, verified_user, url_encode=True)
        args = _replace_identity_placeholders(args, verified_user, url_encode=False)

    for key in list(args.keys()):
        placeholder = f"{{{key}}}"
        if placeholder in endpoint_url:
            val_str = str(args.pop(key))
            if val_str.strip() in (".", ".."):
                elapsed = round((time.perf_counter() - start_time) * 1000, 2)
                return {
                    "success": False,
                    "status_code": 400,
                    "data": None,
                    "latency_ms": elapsed,
                    "error": f"Tham số đường dẫn '{key}' không được là '.' hoặc '..' (chống path traversal).",
                }
            encoded_val = quote(val_str, safe="")
            endpoint_url = endpoint_url.replace(placeholder, encoded_val)

    # Re-validate final URL after all substitutions (defense-in-depth Anti-SSRF)
    final_ok, final_err = validate_endpoint_url(endpoint_url)
    if not final_ok:
        elapsed = round((time.perf_counter() - start_time) * 1000, 2)
        return {
            "success": False,
            "status_code": 403,
            "data": None,
            "latency_ms": elapsed,
            "error": final_err or "URL sau khi điền tham số không hợp lệ.",
        }

    # 4. Perform HTTP request via httpx (attaching signed end-user identity headers when verified)
    method_str = tool.http_method.value if isinstance(tool.http_method, HttpMethod) else str(tool.http_method)
    uses_json_body = method_str not in ("GET", "DELETE")
    body_bytes = (
        json.dumps(args, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if uses_json_body
        else b""
    )
    if verified_user is not None:
        signed_headers = sign_outbound_tool_headers(
            secret=identity_secret,
            user=verified_user,
            body_bytes=body_bytes,
        )
        headers.update(signed_headers)
    if uses_json_body:
        headers.setdefault("Content-Type", "application/json")

    # Merge existing URL query params with GET/DELETE args so httpx doesn't overwrite
    # identity-bound query params (e.g. ?customer_id={{$user_id}}) when LLM also passes params.
    query_params: list[tuple[str, Any]] | None = None
    if not uses_json_body and args:
        parsed_url = urlsplit(endpoint_url)
        existing_q = parse_qsl(parsed_url.query, keep_blank_values=True)
        query_params = existing_q + [(k, v) for k, v in args.items()]
        endpoint_url = urlunsplit((parsed_url.scheme, parsed_url.netloc, parsed_url.path, "", parsed_url.fragment))

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            if method_str == "GET":
                response = await client.get(endpoint_url, params=query_params, headers=headers)
            elif method_str == "POST":
                response = await client.post(endpoint_url, content=body_bytes, headers=headers)
            elif method_str == "PUT":
                response = await client.put(endpoint_url, content=body_bytes, headers=headers)
            elif method_str == "DELETE":
                response = await client.delete(endpoint_url, params=query_params, headers=headers)
            else:
                response = await client.request(method_str, endpoint_url, content=body_bytes, headers=headers)

            elapsed = round((time.perf_counter() - start_time) * 1000, 2)

            # Try parsing JSON response
            try:
                res_data = response.json()
            except Exception:
                res_data = {"raw_text": response.text}

            # 4. Truncate payload if it exceeds 4KB cap
            safe_data = truncate_payload(res_data, max_bytes=4096)

            if response.status_code >= 400:
                return {
                    "success": False,
                    "status_code": response.status_code,
                    "data": safe_data,
                    "latency_ms": elapsed,
                    "error": f"API Doanh nghiệp trả về mã lỗi HTTP {response.status_code}",
                }

            return {
                "success": True,
                "status_code": response.status_code,
                "data": safe_data,
                "latency_ms": elapsed,
                "error": None,
            }

    except httpx.TimeoutException:
        elapsed = round((time.perf_counter() - start_time) * 1000, 2)
        return {
            "success": False,
            "status_code": 408,
            "data": None,
            "latency_ms": elapsed,
            "error": f"TIMEOUT: Hệ thống doanh nghiệp không phản hồi sau {timeout}s",
        }
    except Exception as e:
        elapsed = round((time.perf_counter() - start_time) * 1000, 2)
        return {
            "success": False,
            "status_code": None,
            "data": None,
            "latency_ms": elapsed,
            "error": f"Lỗi kết nối tới endpoint doanh nghiệp: {str(e)}",
        }

