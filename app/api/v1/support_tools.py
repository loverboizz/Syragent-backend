"""
Official Platform Support & Setup Tools API (`/api/v1/support-tools/*`) for `syragent-agent`.

Cleanly separated from `/api/v1/sandbox/*` demo ERP endpoints.
Provides 8 practical, zero-redundancy tools covering the entire user journey:
  1. GET  /estimate-cost                  (Public — cost & Tier advisor)
  2. GET  /my-account                     (Zero-Trust HMAC — verified user & owned services)
  3. GET  /diagnose/{service_code}        (Zero-Trust HMAC — technical health + 5-step setup checklist)
  4. GET  /integration-pack/{service_code}(Hybrid — multi-framework snippet + AI Agent handoff links)
  5. GET  /check-whitelist/{service_code} (Hybrid — 403 CORS / Origin whitelist troubleshooter)
  6. POST /generate-tool-json             (Public — ready-to-paste Tool JSON builder for ToolModal)
  7. GET  /my-billing                     (Zero-Trust HMAC — active Tier, monthly quota & PayOS orders)
  8. GET  /quality-report/{service_code}  (Zero-Trust HMAC — 👍/👎 metrics & top unanswered questions)
"""

import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.sandbox_erp import verify_syragent_hmac
from app.core.config import settings
from app.core.database import get_db
from app.core.permissions import ServiceScopeMode
from app.core.plans import PLANS_CATALOG, get_plan, normalize_plan_code
from app.models.agent import Agent
from app.models.agent_tool import AgentTool
from app.models.billing import PaymentOrder
from app.models.company import Company
from app.models.conversation import ChatMessageRecord, ConversationSession
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.service import Service
from app.models.usage import UsageLog, UsageOperationType
from app.models.user import User, UserRole
from app.services import billing_service
from app.services.usage_service import (
    MODEL_PRICING_PER_1M,
    USD_TO_VND_RATE,
    calculate_cost_usd,
    get_month_start_utc,
    get_or_create_company_quota,
)

router = APIRouter(prefix="/support-tools", tags=["Syragent Support Tools"])

PUBLIC_API_BASE_DEFAULT = "https://syragent-backend.onrender.com"
PUBLIC_FRONTEND_BASE_DEFAULT = "https://syragent-frontend.vercel.app"

_STEP_GUIDANCE = {
    "knowledge": {
        "order": 1,
        "title": "Nạp tài liệu vào Kho Tri thức (RAG)",
        "action": "Vào Dịch vụ → Kho Tri thức & RAG và tải lên ít nhất 1 file (PDF, Word, Excel, TXT) hoặc Q&A.",
        "tab": "knowledge",
    },
    "widget": {
        "order": 2,
        "title": "Nhúng Chat Widget lên website",
        "action": "Dán 1 dòng thẻ <script> trước thẻ </body> của website và đảm bảo tên miền khớp Website Whitelist.",
        "tab": "overview",
    },
    "first_chat": {
        "order": 3,
        "title": "Gửi tin nhắn thử đầu tiên",
        "action": "Mở website (hoặc Playground ở Cấu hình Trợ lý AI) hỏi thử 1 câu trong tài liệu.",
        "tab": "conversations",
    },
    "identity": {
        "order": 4,
        "title": "Xác thực người dùng doanh nghiệp (Mức 2 · tùy chọn)",
        "action": "Vào Cài đặt dịch vụ lấy Identity Secret đặt vào backend doanh nghiệp, tạo route ký JWT HS256 và gọi SyragentWidget.identify().",
        "tab": "settings",
    },
    "identity_tool": {
        "order": 5,
        "title": "Kết nối Công cụ gọi API doanh nghiệp (Mức 2 · tùy chọn)",
        "action": "Vào Công cụ & Hành động đăng ký URL HTTPS công khai của API doanh nghiệp kèm {{$user_id}} rồi bấm Test.",
        "tab": "tools",
    },
}


# ---------------------------------------------------------------------------
# Internal Shared Helpers (reused by both HTTP endpoints & tool_executor fast-path)
# ---------------------------------------------------------------------------
async def _load_verified_user(db: AsyncSession, verified_user_id: str) -> User:
    try:
        parsed_uid = uuid.UUID(str(verified_user_id).strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Không tìm thấy người dùng tương ứng với mã định danh đã xác thực.",
        ) from exc

    res = await db.execute(
        select(User)
        .options(selectinload(User.service_scopes))
        .where(User.id == parsed_uid, User.is_active.is_(True))
    )
    user = res.scalar_one_or_none()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tài khoản không tồn tại hoặc đã bị vô hiệu hóa.",
        )
    return user


def _user_allowed_service_ids(user: User) -> set[uuid.UUID] | None:
    """Return None when user can access all company services, or explicit set of service UUIDs."""
    if user.role == UserRole.SUPER_ADMIN or user.service_scope_mode != ServiceScopeMode.SELECTED.value:
        return None
    return {scope.service_id for scope in (user.service_scopes or [])}


async def _load_scoped_service(
    db: AsyncSession,
    service_code: str,
    user: User,
) -> Service:
    clean_code = (service_code or "").strip().lower()
    if not clean_code:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Vui lòng cung cấp mã dịch vụ (service_code).",
        )

    svc = (
        await db.execute(
            select(Service).where(
                func.lower(Service.code) == clean_code,
                Service.company_id == user.company_id,
            )
        )
    ).scalar_one_or_none()
    if not svc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Không tìm thấy dịch vụ có mã '{service_code}' trong doanh nghiệp của bạn.",
        )

    allowed_ids = _user_allowed_service_ids(user)
    if allowed_ids is not None and svc.id not in allowed_ids:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Tài khoản của bạn chưa được phân quyền truy cập dịch vụ '{service_code}'.",
        )
    return svc


def _assert_no_idor(requested_user_id: str | None, verified_user_id: str) -> None:
    if requested_user_id is not None and requested_user_id.strip() != verified_user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Không được phép truy cập dữ liệu của người dùng khác (IDOR bị chặn).",
        )


# ---------------------------------------------------------------------------
# 1. Estimate Monthly AI Cost & Recommend Tier (Public)
# ---------------------------------------------------------------------------
def estimate_monthly_ai_cost_impl(
    monthly_messages: int,
    model_name: str = "models/gemini-3.6-flash",
    avg_tokens_per_message: int = 1200,
) -> dict[str, Any]:
    msgs = max(1, min(int(monthly_messages), 50_000_000))
    avg_tok = max(100, min(int(avg_tokens_per_message), 20_000))
    total_tokens = msgs * avg_tok
    input_tokens = int(total_tokens * 0.75)
    output_tokens = total_tokens - input_tokens

    clean_model = (model_name or "models/gemini-3.6-flash").strip()
    if clean_model.lower() not in MODEL_PRICING_PER_1M:
        # Match partial friendly name if LLM passes e.g. "gemini-flash" or "claude"
        low = clean_model.lower()
        if "pro" in low and "gemini" in low:
            clean_model = "models/gemini-3.1-pro-preview"
        elif "4o-mini" in low or "mini" in low:
            clean_model = "gpt-4o-mini"
        elif "gpt-4o" in low:
            clean_model = "gpt-4o"
        elif "claude" in low:
            clean_model = "claude-3-5-sonnet-latest"
        elif "deepseek" in low:
            clean_model = "deepseek-chat"
        else:
            clean_model = "models/gemini-3.6-flash"

    selected_usd = float(calculate_cost_usd(clean_model, input_tokens, output_tokens))
    selected_vnd = round(selected_usd * USD_TO_VND_RATE)

    # Compare 3 popular models across price tiers
    comparison = []
    for cmp_model, label in (
        ("models/gemini-3.6-flash", "Gemini 3.6 Flash (Mặc định · Nhanh)"),
        ("gpt-4o-mini", "GPT-4o Mini (Cân bằng)"),
        ("gpt-4o", "GPT-4o Flagship (Cao cấp)"),
        ("claude-3-5-sonnet-latest", "Claude 3.5 Sonnet (Văn phong tự nhiên)"),
    ):
        c_usd = float(calculate_cost_usd(cmp_model, input_tokens, output_tokens))
        comparison.append(
            {
                "model": cmp_model,
                "label": label,
                "estimated_api_cost_usd": round(c_usd, 4),
                "estimated_api_cost_vnd": round(c_usd * USD_TO_VND_RATE),
            }
        )

    # Recommend the most economical Tier covering both tokens and requests
    recommended = PLANS_CATALOG[-1]
    exceeds_enterprise = True
    for plan in PLANS_CATALOG:
        if plan.monthly_token_limit >= total_tokens and plan.monthly_request_limit >= msgs:
            recommended = plan
            exceeds_enterprise = False
            break

    return {
        "input_assumptions": {
            "monthly_messages": msgs,
            "avg_tokens_per_message": avg_tok,
            "estimated_monthly_tokens": total_tokens,
            "selected_model": clean_model,
        },
        "selected_model_api_cost": {
            "estimated_usd": round(selected_usd, 4),
            "estimated_vnd": selected_vnd,
        },
        "model_comparison": comparison,
        "recommended_tier": {
            "plan_code": recommended.code.value,
            "plan_name": recommended.name,
            "price_monthly_vnd": recommended.price_monthly_vnd,
            "price_yearly_vnd": recommended.price_yearly_vnd,
            "yearly_discount_pct": recommended.yearly_discount_pct,
            "monthly_token_limit": recommended.monthly_token_limit,
            "monthly_request_limit": recommended.monthly_request_limit,
            "exceeds_enterprise_limit": exceeds_enterprise,
        },
        "billing_path": "/services?tab=billing",
    }


@router.get(
    "/estimate-cost",
    summary="[Support Tool] Dự toán chi phí AI & gợi ý gói Tier Syragent phù hợp",
)
async def support_estimate_cost(
    monthly_messages: int = Query(..., ge=1, description="Số lượt chat dự kiến mỗi tháng"),
    model_name: str = Query(default="models/gemini-3.6-flash", description="Tên mô hình AI dự kiến sử dụng"),
    avg_tokens_per_message: int = Query(default=1200, ge=100, le=20000, description="Số token trung bình mỗi lượt hỏi đáp RAG"),
):
    return estimate_monthly_ai_cost_impl(
        monthly_messages=monthly_messages,
        model_name=model_name,
        avg_tokens_per_message=avg_tokens_per_message,
    )


# ---------------------------------------------------------------------------
# 2. Get My Syragent Account (Zero-Trust HMAC)
# ---------------------------------------------------------------------------
async def get_my_account_impl(db: AsyncSession, verified_user_id: str) -> dict[str, Any]:
    user = await _load_verified_user(db, verified_user_id)
    company = (
        await db.execute(select(Company).where(Company.id == user.company_id))
    ).scalar_one_or_none()

    svc_stmt = (
        select(Service)
        .where(Service.company_id == user.company_id)
        .order_by(Service.created_at.desc())
    )
    allowed_ids = _user_allowed_service_ids(user)
    if allowed_ids is not None:
        svc_stmt = svc_stmt.where(Service.id.in_(allowed_ids)) if allowed_ids else svc_stmt.where(False)

    services = list((await db.execute(svc_stmt)).scalars().all())
    return {
        "verified": True,
        "user": {
            "id": str(user.id),
            "full_name": user.full_name,
            "email": user.email,
            "role": user.role.value if hasattr(user.role, "value") else str(user.role),
        },
        "company": {
            "id": str(company.id) if company else str(user.company_id),
            "name": company.name if company else None,
        },
        "total_services": len(services),
        "services": [
            {
                "service_code": s.code,
                "service_name": s.name,
                "is_active": s.is_active,
                "service_url": s.service_url,
                "require_verified_identity": bool(s.require_verified_identity),
                "widget_detected": s.widget_last_seen_at is not None,
                "dashboard_url": f"/services/{s.code}/overview",
            }
            for s in services
        ],
    }


@router.get(
    "/my-account",
    summary="[Zero-Trust HMAC] Lấy thông tin tài khoản & danh sách dịch vụ của chính người dùng",
)
async def support_my_account(
    db: Annotated[AsyncSession, Depends(get_db)],
    verified_user_id: Annotated[str, Depends(verify_syragent_hmac)],
    user_id: str | None = Query(default=None),
):
    _assert_no_idor(user_id, verified_user_id)
    return await get_my_account_impl(db, verified_user_id)


# ---------------------------------------------------------------------------
# 3. Diagnose My Service (Technical Health + Live 5-Step Onboarding Checklist)
# ---------------------------------------------------------------------------
async def diagnose_my_service_impl(
    db: AsyncSession,
    *,
    verified_user_id: str,
    service_code: str,
) -> dict[str, Any]:
    user = await _load_verified_user(db, verified_user_id)
    service = await _load_scoped_service(db, service_code, user)
    company = (
        await db.execute(select(Company).where(Company.id == service.company_id))
    ).scalar_one_or_none()
    agent = (
        await db.execute(select(Agent).where(Agent.service_id == service.id))
    ).scalar_one_or_none()

    total_chunks = 0
    active_chunks = 0
    knowledge_docs: list[str] = []
    active_tools_list: list[dict[str, str]] = []
    identity_tools: list[str] = []

    if agent is not None:
        total_chunks = int(
            (await db.execute(select(func.count(KnowledgeChunk.id)).where(KnowledgeChunk.agent_id == agent.id))).scalar()
            or 0
        )
        active_chunks = int(
            (
                await db.execute(
                    select(func.count(KnowledgeChunk.id)).where(
                        KnowledgeChunk.agent_id == agent.id,
                        KnowledgeChunk.is_active.is_(True),
                    )
                )
            ).scalar()
            or 0
        )
        src_rows = (
            await db.execute(
                select(KnowledgeChunk.source).where(KnowledgeChunk.agent_id == agent.id).distinct()
            )
        ).all()
        knowledge_docs = [r[0] for r in src_rows if r[0]]

        tools = list(
            (
                await db.execute(
                    select(AgentTool).where(
                        AgentTool.agent_id == agent.id,
                        AgentTool.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        for t in tools:
            active_tools_list.append(
                {
                    "tool_name": t.name,
                    "method": t.http_method.value if hasattr(t.http_method, "value") else str(t.http_method),
                    "uses_user_identity": "{{$user_" in (t.endpoint_url or ""),
                }
            )
            if "{{$user_" in (t.endpoint_url or ""):
                identity_tools.append(t.name)

    session_count = int(
        (
            await db.execute(
                select(func.count(ConversationSession.id)).where(ConversationSession.service_id == service.id)
            )
        ).scalar()
        or 0
    )
    verified_count = int(
        (
            await db.execute(
                select(func.count(ConversationSession.id)).where(
                    ConversationSession.service_id == service.id,
                    ConversationSession.external_user_id.is_not(None),
                )
            )
        ).scalar()
        or 0
    )
    tool_success = int(
        (
            await db.execute(
                select(func.count(UsageLog.id)).where(
                    UsageLog.service_id == service.id,
                    UsageLog.operation_type == UsageOperationType.REACT_LOOP.value,
                    UsageLog.status == "success",
                )
            )
        ).scalar()
        or 0
    )

    last_seen = service.widget_last_seen_at
    steps = [
        {"key": "knowledge", "done": active_chunks > 0, "detail": f"{active_chunks} đoạn tri thức đang bật"},
        {
            "key": "widget",
            "done": last_seen is not None,
            "detail": (
                f"Đã phát hiện trên {service.widget_last_seen_origin} lúc {last_seen.isoformat()}"
                if last_seen
                else "Chưa phát hiện widget được tải từ website trong whitelist"
            ),
        },
        {"key": "first_chat", "done": session_count > 0, "detail": f"{session_count} cuộc trò chuyện"},
        {"key": "identity", "done": verified_count > 0, "detail": f"{verified_count} phiên đã xác thực người dùng"},
        {
            "key": "identity_tool",
            "done": bool(identity_tools) and tool_success > 0,
            "detail": (
                f"Tool cá nhân hóa: {', '.join(identity_tools)}"
                if identity_tools
                else "Chưa có tool nào dùng {{$user_id}}"
            ),
        },
    ]

    warnings: list[str] = []
    if not service.is_active:
        warnings.append("Dịch vụ đang tạm dừng (is_active=False): widget sẽ báo 'Service not found or is currently inactive'.")
    if agent is None:
        warnings.append("Chưa khởi tạo AI Agent. Vào tab 'Cấu hình Trợ lý AI' để lưu cấu hình.")
    elif total_chunks == 0:
        warnings.append("Kho Tri thức đang trống (0 đoạn). Hãy nạp tài liệu ở tab 'Kho Tri thức & RAG'.")
    elif active_chunks == 0:
        warnings.append(f"Toàn bộ {total_chunks} đoạn tri thức đang bị tắt. Hãy bật lại ở tab 'Kho Tri thức & RAG'.")
    if identity_tools and verified_count == 0:
        warnings.append(
            "Đã tạo tool dùng {{$user_id}} nhưng chưa có phiên nào gửi JWT hợp lệ — cần tích hợp SyragentWidget.identify() ở website."
        )
    if service.require_verified_identity and verified_count == 0:
        warnings.append("Đang bật Strict Mode: khách chưa gửi JWT hợp lệ sẽ nhận lỗi 401.")

    next_step_obj = None
    for st in steps:
        if not st["done"]:
            g = _STEP_GUIDANCE[st["key"]]
            next_step_obj = {
                "step_number": g["order"],
                "key": st["key"],
                "title": g["title"],
                "instruction": g["action"],
                "dashboard_path": f"/services/{service.code}/{g['tab']}",
            }
            break

    done_count = sum(1 for st in steps if st["done"])
    return {
        "service_code": service.code,
        "service_name": service.name,
        "company_name": company.name if company else None,
        "is_active": service.is_active,
        "whitelisted_service_url": service.service_url,
        "require_verified_identity": bool(service.require_verified_identity),
        "agent_configured": agent is not None,
        "llm_provider": agent.llm_provider if agent else None,
        "llm_model": agent.model_name if agent else None,
        "temperature": agent.temperature if agent else None,
        "knowledge_chunks_total": total_chunks,
        "knowledge_chunks_active": active_chunks,
        "knowledge_documents": knowledge_docs,
        "active_tools_count": len(active_tools_list),
        "active_tools": active_tools_list,
        "setup_progress": f"{done_count}/5",
        "setup_steps": steps,
        "next_step": next_step_obj,
        "health_status": "HEALTHY" if not warnings else f"NEEDS_ATTENTION ({len(warnings)} warnings)",
        "warnings": warnings,
    }


@router.get(
    "/diagnose/{service_code}",
    summary="[Zero-Trust HMAC] Chẩn đoán sức khỏe dịch vụ & tiến độ setup 5 bước",
)
async def support_diagnose_service(
    service_code: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    verified_user_id: Annotated[str, Depends(verify_syragent_hmac)],
    user_id: str | None = Query(default=None),
):
    _assert_no_idor(user_id, verified_user_id)
    return await diagnose_my_service_impl(
        db,
        verified_user_id=verified_user_id,
        service_code=service_code,
    )


# ---------------------------------------------------------------------------
# 4. Get Integration Handoff Pack (Multi-framework snippet + AI Agent links)
# ---------------------------------------------------------------------------
async def get_integration_handoff_pack_impl(
    db: AsyncSession,
    *,
    service_code: str,
    level: int = 2,
    framework: str = "html",
    verified_user_id: str | None = None,
) -> dict[str, Any]:
    clean_code = (service_code or "").strip()
    if verified_user_id:
        user = await _load_verified_user(db, verified_user_id)
        service = await _load_scoped_service(db, clean_code, user)
    else:
        service = (
            await db.execute(select(Service).where(func.lower(Service.code) == clean_code.lower()))
        ).scalar_one_or_none()
        if not service:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Không tìm thấy dịch vụ có mã '{service_code}'.",
            )

    lvl = 1 if int(level) == 1 else 2
    fw = (framework or "html").strip().lower()
    api_base = PUBLIC_API_BASE_DEFAULT
    fe_base = (settings.FRONTEND_BASE_URL or PUBLIC_FRONTEND_BASE_DEFAULT).rstrip("/")
    if "localhost" in fe_base or "127.0.0.1" in fe_base:
        fe_base = PUBLIC_FRONTEND_BASE_DEFAULT

    script_tag = f'<script src="{api_base}/widget.js" data-service="{service.code}" defer></script>'
    snippets = {
        "html": f"<!-- Dán ngay trước thẻ đóng </body> -->\n{script_tag}",
        "react": f"<!-- Dán vào file index.html (Vite/CRA) ngay trước thẻ </body> -->\n{script_tag}",
        "nextjs": (
            'import Script from "next/script";\n\n'
            f'// Đặt trong <body> của app/layout.tsx:\n'
            f'<Script src="{api_base}/widget.js" data-service="{service.code}" strategy="afterInteractive" />'
        ),
        "laravel": f"{{{{-- Dán vào layouts/app.blade.php trước thẻ </body> --}}}} \n{script_tag}",
        "django": f"{{# Dán vào base.html trước thẻ </body> #}}\n{script_tag}",
        "fastapi": f"<!-- Dán vào template HTML gốc trước thẻ </body> -->\n{script_tag}",
    }
    chosen_fw = fw if fw in snippets else "html"

    qs = f"?service_code={service.code}" + ("&level=1" if lvl == 1 else "")
    llms_full_url = f"{api_base}/llms-full.txt{qs}"
    readme_url = f"{api_base}/README.md{qs}"
    docs_url = f"{fe_base}/docs/overview?service={service.code}" + ("&level=1" if lvl == 1 else "")

    level_note = (
        "Mức 1 (chỉ nhúng Chat Widget + RAG, không cần sửa backend)"
        if lvl == 1
        else "Mức 2 (nhúng Chat Widget + tạo route auth ký JWT HS256 ở backend + gắn identify/onTokenExpired/logout ở frontend + gắn xác minh HMAC lên các API nghiệp vụ sẵn có của dự án và xuất JSON khai báo Tool)"
    )
    ai_agent_prompt = (
        f"Hãy đọc tài liệu tích hợp Syragent tại: {llms_full_url}\n"
        f"Sau đó tích hợp Syragent vào dự án hiện tại cho dịch vụ `{service.code}` theo {level_note}.\n"
        f"Quy tắc bắt buộc: đọc SYRAGENT_IDENTITY_SECRET từ biến môi trường backend (KHÔNG hardcode vào frontend/git); "
        f"Endpoint của Tool phải trỏ vào API nghiệp vụ thật của dự án hiện tại (KHÔNG trỏ về máy chủ Syragent)."
    )

    return {
        "service_code": service.code,
        "service_name": service.name,
        "is_active": service.is_active,
        "whitelisted_service_url": service.service_url,
        "level": lvl,
        "framework": chosen_fw,
        "widget_snippet": snippets[chosen_fw],
        "llms_full_url": llms_full_url,
        "readme_url": readme_url,
        "docs_url": docs_url,
        "ai_agent_prompt": ai_agent_prompt,
        "where_to_get_identity_secret": f"Syragent Dashboard → chọn dịch vụ '{service.code}' → Cài đặt dịch vụ → Xác thực người dùng doanh nghiệp (Mức 2) → bấm Copy",
    }


@router.get(
    "/integration-pack/{service_code}",
    summary="[Support Tool] Lấy mã nhúng theo framework + link & lệnh cho AI Agent tự cài",
)
async def support_integration_pack(
    service_code: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    level: int = Query(default=2, ge=1, le=2),
    framework: str = Query(default="html", description="html | react | nextjs | laravel | django | fastapi"),
):
    verified_uid: str | None = None
    if request.headers.get("X-Syragent-Signature"):
        verified_uid = await verify_syragent_hmac(request)
    return await get_integration_handoff_pack_impl(
        db,
        service_code=service_code,
        level=level,
        framework=framework,
        verified_user_id=verified_uid,
    )


# ---------------------------------------------------------------------------
# 5. Check Domain Whitelist (403 CORS / Origin Troubleshooter)
# ---------------------------------------------------------------------------
async def check_domain_whitelist_impl(
    db: AsyncSession,
    *,
    service_code: str,
    website_url: str,
    verified_user_id: str | None = None,
) -> dict[str, Any]:
    clean_code = (service_code or "").strip()
    if verified_user_id:
        user = await _load_verified_user(db, verified_user_id)
        service = await _load_scoped_service(db, clean_code, user)
    else:
        service = (
            await db.execute(select(Service).where(func.lower(Service.code) == clean_code.lower()))
        ).scalar_one_or_none()
        if not service:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Không tìm thấy dịch vụ có mã '{service_code}'.",
            )

    raw_url = (website_url or "").strip()
    if raw_url and "://" not in raw_url:
        raw_url = "https://" + raw_url

    caller_parsed = urlparse(raw_url)
    allowed_parsed = urlparse(service.service_url or "")

    caller_host = (caller_parsed.hostname or "").strip().lower().rstrip(".")
    allowed_host = (allowed_parsed.hostname or "").strip().lower().rstrip(".")
    caller_scheme = (caller_parsed.scheme or "").lower()
    allowed_scheme = (allowed_parsed.scheme or "").lower()

    allowed = True
    reason_code = "ok"
    message = "Tên miền website khớp với Website Whitelist của dịch vụ."
    fix_instruction = None

    if not service.is_active:
        allowed = False
        reason_code = "service_inactive"
        message = f"Dịch vụ '{service.code}' hiện đang ở trạng thái TẠM DỪNG (is_active=False)."
        fix_instruction = f"Vào Dashboard → chọn dịch vụ '{service.code}' → Cài đặt dịch vụ → bật lại công tắc 'Trạng thái hoạt động'."
    elif not caller_host:
        allowed = False
        reason_code = "invalid_url"
        message = "URL website cung cấp không hợp lệ."
        fix_instruction = "Nhập đầy đủ URL website có giao thức, ví dụ: https://shop.cuahang.vn"
    elif caller_host != allowed_host:
        allowed = False
        if caller_host.removeprefix("www.") == allowed_host.removeprefix("www."):
            reason_code = "subdomain_mismatch"
            message = f"Lệch tiền tố 'www.': Website đang chạy trên '{caller_host}' nhưng Whitelist đang lưu '{allowed_host}'."
        else:
            reason_code = "domain_mismatch"
            message = f"Khác tên miền: Website đang chạy trên '{caller_host}' nhưng Whitelist đang lưu '{allowed_host}' (sẽ bị chặn HTTP 403)."
        fix_instruction = (
            f"Vào Dashboard → chọn dịch vụ '{service.code}' → Cài đặt dịch vụ → đổi 'Website Whitelist' thành '{caller_scheme}://{caller_host}' rồi bấm Lưu."
        )
    elif allowed_scheme == "https" and caller_scheme == "http":
        allowed = False
        reason_code = "scheme_mismatch"
        message = "Lệch giao thức: Whitelist yêu cầu HTTPS nhưng website đang mở bằng HTTP."
        fix_instruction = f"Mở website qua HTTPS ({allowed_scheme}://{caller_host}) hoặc cập nhật lại Whitelist ở Cài đặt dịch vụ."

    return {
        "service_code": service.code,
        "service_is_active": service.is_active,
        "allowed": allowed,
        "reason_code": reason_code,
        "message": message,
        "website_origin": f"{caller_scheme}://{caller_host}" if caller_host else raw_url,
        "whitelisted_origin": f"{allowed_scheme}://{allowed_host}" if allowed_host else service.service_url,
        "fix_instruction": fix_instruction,
    }


@router.get(
    "/check-whitelist/{service_code}",
    summary="[Support Tool] Kiểm tra lỗi 403 CORS / Domain Whitelist cho website",
)
async def support_check_whitelist(
    service_code: str,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    website_url: str = Query(..., description="URL website đang nhúng widget (VD: https://www.myshop.vn/cart)"),
):
    verified_uid: str | None = None
    if request.headers.get("X-Syragent-Signature"):
        verified_uid = await verify_syragent_hmac(request)
    return await check_domain_whitelist_impl(
        db,
        service_code=service_code,
        website_url=website_url,
        verified_user_id=verified_uid,
    )


# ---------------------------------------------------------------------------
# 6. Generate Tool Import JSON (Ready for 1-click paste in ToolModal)
# ---------------------------------------------------------------------------
class GenerateToolJsonRequest(BaseModel):
    tool_name: str = Field(..., description="Tên hàm gợi ý (VD: list_my_orders)")
    business_api_url: str = Field(..., description="URL HTTPS công khai của API doanh nghiệp")
    http_method: str = Field(default="GET", description="GET | POST | PUT | DELETE")
    description: str = Field(..., description="Mô tả khi nào AI nên gọi công cụ này")
    requires_user_identity: bool = Field(
        default=True,
        description="True nếu API trả dữ liệu cá nhân của khách đang đăng nhập (tự gắn {{$user_id}})",
    )
    user_id_param_name: str = Field(
        default="customer_id",
        description="Tên query param nhận ID người dùng (nếu URL chưa chứa {{$user_id}})",
    )
    extra_params: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Danh sách tham số nghiệp vụ bổ sung do khách cung cấp (VD: [{name, type, description, required}])",
    )


_FORBIDDEN_IDENTITY_PARAM_NAMES = {"user_id", "customer_id", "uid", "account_id", "member_id", "sub"}


def generate_tool_import_json_impl(payload: GenerateToolJsonRequest) -> dict[str, Any]:
    raw_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", (payload.tool_name or "custom_tool").strip().lower()).strip("_")
    safe_name = raw_name or "custom_tool"
    method = (payload.http_method or "GET").strip().upper()
    if method not in {"GET", "POST", "PUT", "DELETE"}:
        method = "GET"

    url = (payload.business_api_url or "").strip()
    low_url = url.lower()
    warnings: list[str] = []

    if "syragent-backend.onrender.com" in low_url or "/api/v1/sandbox/" in low_url or "/api/syragent" in low_url:
        warnings.append(
            "CẢNH BÁO: Endpoint URL đang trỏ vào máy chủ Syragent hoặc đường dẫn sandbox. "
            "Bạn PHẢI thay bằng URL HTTPS công khai của chính API trên backend doanh nghiệp bạn (VD: https://api.cuahang.vn/api/orders)."
        )
    if "://localhost" in low_url or "://127.0.0.1" in low_url:
        warnings.append(
            "Lưu ý: Máy chủ Syragent trên production không gọi được vào localhost/127.0.0.1. "
            "Hãy deploy API lên HTTPS công khai (hoặc dùng ngrok/cloudflared khi test)."
        )

    final_url = url
    if payload.requires_user_identity and "{{$user_id}}" not in final_url:
        param_key = re.sub(r"[^a-zA-Z0-9_]+", "", (payload.user_id_param_name or "customer_id").strip()) or "customer_id"
        sep = "&" if "?" in final_url else "?"
        final_url = f"{final_url}{sep}{param_key}={{{{$user_id}}}}"

    properties: dict[str, Any] = {}
    required: list[str] = []
    dropped_identity_params: list[str] = []

    for item in payload.extra_params or []:
        if not isinstance(item, dict):
            continue
        p_name = str(item.get("name") or "").strip()
        if not p_name:
            continue
        if payload.requires_user_identity and p_name.lower() in _FORBIDDEN_IDENTITY_PARAM_NAMES:
            dropped_identity_params.append(p_name)
            continue
        properties[p_name] = {
            "type": str(item.get("type") or "string"),
            "description": str(item.get("description") or f"Tham số {p_name}"),
        }
        if item.get("required", True):
            required.append(p_name)

    if dropped_identity_params:
        warnings.append(
            f"Đã tự động loại bỏ tham số {', '.join(dropped_identity_params)} khỏi parameters_schema để chống IDOR "
            f"(ID khách sẽ do server Syragent tự điền vào {{{{$user_id}}}})."
        )

    tool_json = {
        "name": safe_name,
        "description": (payload.description or "").strip(),
        "http_method": method,
        "endpoint_url": final_url,
        "action_type": "SYNC",
        "parameters_schema": {
            "type": "object",
            "properties": properties,
            "required": required,
        },
    }

    return {
        "tool_json": tool_json,
        "warnings": warnings,
        "how_to_import": (
            "Sao chép toàn bộ khối `tool_json` → vào Syragent Dashboard → chọn dịch vụ → "
            "tab 'Công cụ & Hành động' → bấm 'Thêm công cụ mới' → bấm 'Nhập nhanh từ JSON' → dán vào và bấm Lưu."
        ),
    }


@router.post(
    "/generate-tool-json",
    summary="[Support Tool] Sinh khối JSON cấu hình Tool chuẩn Zero-Trust để dán 1 chạm vào ToolModal",
)
async def support_generate_tool_json(payload: GenerateToolJsonRequest):
    return generate_tool_import_json_impl(payload)


# ---------------------------------------------------------------------------
# 7. Get My Billing, Quota & Recent PayOS Orders (Zero-Trust HMAC)
# ---------------------------------------------------------------------------
async def get_my_billing_impl(db: AsyncSession, verified_user_id: str) -> dict[str, Any]:
    user = await _load_verified_user(db, verified_user_id)
    sub = await billing_service.get_or_create_subscription(db, user.company_id)
    plan = get_plan(normalize_plan_code(sub.plan_code))
    quota = await get_or_create_company_quota(db, user.company_id)

    month_start = get_month_start_utc()
    usage_stmt = select(
        func.coalesce(func.sum(UsageLog.total_tokens), 0),
        func.count(UsageLog.id),
    ).where(
        UsageLog.company_id == user.company_id,
        UsageLog.created_at >= month_start,
        UsageLog.status != "quota_exceeded",
    )
    month_tokens, month_requests = (await db.execute(usage_stmt)).one()
    month_tokens = int(month_tokens or 0)
    month_requests = int(month_requests or 0)

    token_pct = (
        round((month_tokens / quota.monthly_token_limit) * 100, 2)
        if quota.monthly_token_limit > 0
        else 0.0
    )
    req_pct = (
        round((month_requests / quota.monthly_request_limit) * 100, 2)
        if quota.monthly_request_limit > 0
        else 0.0
    )

    days_remaining: int | None = None
    if sub.current_period_end is not None:
        delta = sub.current_period_end - datetime.now(timezone.utc)
        days_remaining = max(0, int((delta.total_seconds() + 86399) // 86400))

    orders, total_orders = await billing_service.list_payment_orders(
        db,
        company_id=user.company_id,
        limit=5,
        offset=0,
    )

    return {
        "verified": True,
        "subscription": {
            "plan_code": plan.code.value,
            "plan_name": plan.name,
            "billing_cycle": sub.billing_cycle,
            "status": sub.status,
            "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
            "days_remaining": days_remaining,
            "pending_plan_code": sub.pending_plan_code,
        },
        "quota_month_to_date": {
            "month_tokens_used": month_tokens,
            "monthly_token_limit": quota.monthly_token_limit,
            "token_usage_pct": token_pct,
            "month_requests_used": month_requests,
            "monthly_request_limit": quota.monthly_request_limit,
            "request_usage_pct": req_pct,
            "enforcement_mode": quota.enforcement_mode,
        },
        "total_payment_orders": total_orders,
        "recent_orders": [
            {
                "order_code": o.order_code,
                "plan_code": o.plan_code,
                "billing_cycle": o.billing_cycle,
                "amount_vnd": o.amount_vnd,
                "status": o.status,
                "provider": o.provider,
                "paid_at": o.paid_at.isoformat() if o.paid_at else None,
                "created_at": o.created_at.isoformat() if o.created_at else None,
            }
            for o in orders
        ],
        "billing_path": "/services?tab=billing",
    }


@router.get(
    "/my-billing",
    summary="[Zero-Trust HMAC] Tra cứu gói Tier, hạn mức Token tháng này & đơn thanh toán PayOS",
)
async def support_my_billing(
    db: Annotated[AsyncSession, Depends(get_db)],
    verified_user_id: Annotated[str, Depends(verify_syragent_hmac)],
    user_id: str | None = Query(default=None),
):
    _assert_no_idor(user_id, verified_user_id)
    return await get_my_billing_impl(db, verified_user_id)


# ---------------------------------------------------------------------------
# 8. Service Quality Report (👍/👎 & Recent Negative / Needs-Support Questions)
# ---------------------------------------------------------------------------
async def get_service_quality_report_impl(
    db: AsyncSession,
    *,
    verified_user_id: str,
    service_code: str,
    days: int = 30,
) -> dict[str, Any]:
    user = await _load_verified_user(db, verified_user_id)
    service = await _load_scoped_service(db, service_code, user)
    window_days = max(1, min(int(days), 90))
    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)

    total_sessions = int(
        (
            await db.execute(
                select(func.count(ConversationSession.id)).where(
                    ConversationSession.service_id == service.id,
                    ConversationSession.created_at >= cutoff,
                )
            )
        ).scalar()
        or 0
    )
    needs_support_sessions = int(
        (
            await db.execute(
                select(func.count(ConversationSession.id)).where(
                    ConversationSession.service_id == service.id,
                    ConversationSession.created_at >= cutoff,
                    ConversationSession.status == "needs_support",
                )
            )
        ).scalar()
        or 0
    )

    thumbs_up = int(
        (
            await db.execute(
                select(func.count(ChatMessageRecord.id))
                .join(ConversationSession, ChatMessageRecord.session_id == ConversationSession.id)
                .where(
                    ConversationSession.service_id == service.id,
                    ChatMessageRecord.created_at >= cutoff,
                    ChatMessageRecord.feedback == "up",
                )
            )
        ).scalar()
        or 0
    )
    thumbs_down = int(
        (
            await db.execute(
                select(func.count(ChatMessageRecord.id))
                .join(ConversationSession, ChatMessageRecord.session_id == ConversationSession.id)
                .where(
                    ConversationSession.service_id == service.id,
                    ChatMessageRecord.created_at >= cutoff,
                    ChatMessageRecord.feedback == "down",
                )
            )
        ).scalar()
        or 0
    )

    total_rated = thumbs_up + thumbs_down
    satisfaction_pct = round((thumbs_up / total_rated) * 100, 1) if total_rated > 0 else None

    # Fetch up to 5 recent downvoted assistant messages + the preceding user prompt
    down_msgs = list(
        (
            await db.execute(
                select(ChatMessageRecord)
                .join(ConversationSession, ChatMessageRecord.session_id == ConversationSession.id)
                .where(
                    ConversationSession.service_id == service.id,
                    ChatMessageRecord.created_at >= cutoff,
                    ChatMessageRecord.feedback == "down",
                )
                .order_by(ChatMessageRecord.created_at.desc())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )

    negative_samples: list[dict[str, Any]] = []
    for dm in down_msgs:
        prev_user_msg = (
            await db.execute(
                select(ChatMessageRecord)
                .where(
                    ChatMessageRecord.session_id == dm.session_id,
                    ChatMessageRecord.role == "user",
                    ChatMessageRecord.created_at <= dm.created_at,
                )
                .order_by(ChatMessageRecord.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        negative_samples.append(
            {
                "customer_question": (prev_user_msg.content[:220] if prev_user_msg else "(Không rõ câu hỏi)"),
                "assistant_reply_excerpt": (dm.content or "")[:220],
                "rated_at": dm.created_at.isoformat() if dm.created_at else None,
            }
        )

    return {
        "service_code": service.code,
        "service_name": service.name,
        "window_days": window_days,
        "total_sessions": total_sessions,
        "needs_support_sessions": needs_support_sessions,
        "thumbs_up_count": thumbs_up,
        "thumbs_down_count": thumbs_down,
        "satisfaction_rate_pct": satisfaction_pct,
        "recent_disliked_interactions": negative_samples,
        "conversations_path": f"/services/{service.code}/conversations",
        "knowledge_path": f"/services/{service.code}/knowledge",
    }


@router.get(
    "/quality-report/{service_code}",
    summary="[Zero-Trust HMAC] Báo cáo chất lượng trả lời (👍/👎) & câu hỏi khách không hài lòng",
)
async def support_quality_report(
    service_code: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    verified_user_id: Annotated[str, Depends(verify_syragent_hmac)],
    user_id: str | None = Query(default=None),
    days: int = Query(default=30, ge=1, le=90),
):
    _assert_no_idor(user_id, verified_user_id)
    return await get_service_quality_report_impl(
        db,
        verified_user_id=verified_user_id,
        service_code=service_code,
        days=days,
    )
