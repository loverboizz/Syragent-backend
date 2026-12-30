"""
Public Chat Endpoint for Embedded Widget & RAG Inference.

Handles:
  - POST /api/v1/chat/{service_code} : Ask a question to a Service's AI Agent
  - Origin / Domain Whitelist security validation against service.service_url
  - Vector similarity search (HNSW Cosine) + LLM Response Generation
"""

import math
import threading
import time
import uuid
from collections import OrderedDict, deque
from urllib.parse import urlparse
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import decode_access_token
from app.models.agent import Agent
from app.models.company import Company
from app.models.service import Service
from app.models.usage import UsageOperationType
from app.models.user import User
from app.models.conversation import ConversationSession, ChatMessageRecord
from app.schemas.document import RAGQueryRequest, RAGQueryResponse
from app.schemas.conversation import (
    ChatMessageResponse,
    MessageFeedbackRequest,
    MessageFeedbackResponse,
    VisitorHistoryResponse,
)
from app.services.identity_service import (
    IdentityVerificationError,
    VerifiedEndUser,
    decrypt_identity_secret,
    format_verified_user_runtime_context,
    verify_enterprise_identity_token,
)
from app.services.rag_service import (
    answer_rag_query,
    stream_rag_query,
    summarize_earlier_turns,
)
from app.services.usage_service import check_quota_allowed, record_usage

router = APIRouter(prefix="/chat", tags=["Chat"])


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding window rate limiter with bounded LRU eviction."""

    def __init__(
        self,
        max_requests: int = 20,
        window_seconds: int = 60,
        max_keys: int = 10_000,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def is_allowed(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = deque()
                self._buckets[key] = bucket
            else:
                self._buckets.move_to_end(key)
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()

            if len(bucket) >= self.max_requests:
                if bucket:
                    retry_after = max(
                        1, math.ceil(self.window_seconds - (now - bucket[0]))
                    )
                else:
                    retry_after = max(1, math.ceil(self.window_seconds))
                while len(self._buckets) > self.max_keys:
                    self._buckets.popitem(last=False)
                return False, retry_after

            bucket.append(now)
            while len(self._buckets) > self.max_keys:
                self._buckets.popitem(last=False)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


chat_rate_limiter = SlidingWindowRateLimiter()


def _get_client_ip(request: Request) -> str:
    if request:
        xff = request.headers.get("x-forwarded-for") or request.headers.get("X-Forwarded-For")
        if xff:
            first_ip = xff.split(",")[0].strip()
            if first_ip:
                return first_ip
        if request.client and request.client.host:
            return request.client.host
    return "unknown"


def _enforce_chat_rate_limit(request: Request, service_code: str) -> None:
    client_ip = _get_client_ip(request)
    rate_key = f"{client_ip}:{service_code}"
    allowed, retry_after = chat_rate_limiter.is_allowed(rate_key)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Bạn đã gửi quá nhiều tin nhắn trong thời gian ngắn. "
                f"Vui lòng thử lại sau {retry_after} giây."
            ),
            headers={"Retry-After": str(retry_after)},
        )


async def _build_authenticated_user_context(
    authorization: str | None,
    db: AsyncSession,
    target_service: Service | None = None,
) -> str:
    """
    If the widget visitor is logged into the Syragent dashboard and passes a valid
    Bearer JWT token, resolve their User, Company, and owned Services ONLY when
    interacting with their own company's service or the platform support bot (`syragent-agent`).
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        return ""
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        return ""

    payload = decode_access_token(token)
    if not payload or not payload.get("sub"):
        return ""

    try:
        import uuid as _uuid
        user_id = _uuid.UUID(str(payload["sub"]))
        user_res = await db.execute(
            select(User)
            .options(selectinload(User.service_scopes))
            .where(User.id == user_id)
        )
        user = user_res.scalar_one_or_none()
        if not user or not user.is_active:
            return ""
        token_tv = payload.get("tv")
        if token_tv is None or int(token_tv) != int(user.token_version):
            return ""

        # Prevent cross-tenant admin context leakage into another tenant's chat prompt
        if target_service is not None:
            is_own_company = user.company_id == target_service.company_id
            is_platform_support = (target_service.code or "").strip().lower() == "syragent-agent"
            if not is_own_company and not is_platform_support:
                return ""

        comp_res = await db.execute(select(Company).where(Company.id == user.company_id))
        company = comp_res.scalar_one_or_none()

        from app.core.deps import apply_service_scope_filter
        svc_stmt = apply_service_scope_filter(
            select(Service).where(Service.company_id == user.company_id),
            user,
            Service.id,
        )
        svc_res = await db.execute(svc_stmt)
        services = svc_res.scalars().all()

        svc_descriptions = [
            f"{s.code} (Tên: '{s.name}', Trạng thái: {'Đang bật' if s.is_active else 'Tạm ngưng'}, URL: {s.service_url})"
            for s in services
        ]
        svc_str = "; ".join(svc_descriptions) if svc_descriptions else "Chưa tạo dịch vụ nào"

        return (
            f"[NGỮ CẢNH HỆ THỐNG - NGƯỜI DÙNG SYRAGENT ĐANG ĐĂNG NHẬP: "
            f"Email='{user.email}', Công ty='{company.name if company else 'N/A'}', "
            f"Danh sách dịch vụ sở hữu (service_code): {svc_str}. "
            f"Nếu người dùng hỏi kiểm tra dịch vụ hoặc lấy mã nhúng của họ mà không ghi rõ mã, "
            f"hãy chủ động dùng service_code trong danh sách trên để gọi công cụ hỗ trợ.]\n"
        )
    except Exception:
        return ""


def _verify_origin_whitelist(
    origin: str | None,
    referer: str | None,
    allowed_service_url: str,
) -> bool:
    """
    Validate that the incoming request originates from the domain whitelisted
    in `service.service_url`.
    """
    # In development mode, allow direct client calls, local files (file:// or origin: null), and localhost
    if settings.is_development:
        if not origin and not referer:
            return True
        if origin == "null" or (origin and origin.startswith("file:")):
            return True
        if referer and referer.startswith("file:"):
            return True

    caller_header = origin or referer
    if not caller_header:
        # If neither Origin nor Referer is provided in production, reject
        return False

    caller_parsed = urlparse(caller_header)
    allowed_parsed = urlparse(allowed_service_url)

    # Reject crafted URLs with userinfo (e.g. https://allowed.com:443@evil.com)
    if caller_parsed.username is not None or caller_parsed.password is not None:
        return False

    caller_host = (caller_parsed.hostname or "").strip().lower().rstrip(".")
    allowed_host = (allowed_parsed.hostname or "").strip().lower().rstrip(".")
    if not caller_host or not allowed_host:
        return False

    # In development, allow requests from localhost / 127.0.0.1 on any port (e.g. 5500, 8000, 3000)
    if settings.is_development and caller_host in ("localhost", "127.0.0.1"):
        return True

    if caller_host != allowed_host:
        return False

    # In production, enforce scheme match (prevent http:// downgrade when https:// is whitelisted)
    if not settings.is_development and allowed_parsed.scheme and caller_parsed.scheme:
        if caller_parsed.scheme.lower() != allowed_parsed.scheme.lower():
            return False

    return True


_WIDGET_SEEN_THROTTLE_SECONDS = 600


async def _record_widget_seen(db: AsyncSession, service: Service, caller: str | None) -> None:
    """Persist that widget.js was loaded from a real (whitelisted) origin. Never raises."""
    if not caller:
        return
    try:
        parsed = urlparse(caller)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return
        origin_str = f"{parsed.scheme}://{parsed.netloc}"[:255]
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        last = getattr(service, "widget_last_seen_at", None)
        if last is not None and (now - last).total_seconds() < _WIDGET_SEEN_THROTTLE_SECONDS \
                and service.widget_last_seen_origin == origin_str:
            return
        service.widget_last_seen_at = now
        service.widget_last_seen_origin = origin_str
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass


_RESERVED_VERIFIED_PREFIX = "ext_user:"


def _reject_reserved_anonymous_visitor_id(raw_visitor_id: str | None) -> str:
    """
    Block unauthenticated callers from spoofing verified enterprise session keys
    (`ext_user:{sub}`) to hijack or read another user's private conversation history.
    """
    cleaned = (raw_visitor_id or "").strip()
    if cleaned.lower().startswith(_RESERVED_VERIFIED_PREFIX):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "identity_required",
                "message": "Không thể truy cập phiên người dùng đã xác thực khi thiếu X-Syragent-Identity hợp lệ.",
            },
        )
    return cleaned


def _resolve_enterprise_identity(
    service: Service,
    x_syragent_identity: str | None,
) -> tuple[VerifiedEndUser | None, str | None]:
    """
    Verify optional/required `X-Syragent-Identity` HS256 JWT against the Service's
    decrypted `identity_secret`. Returns `(verified_user, plain_identity_secret)`.
    Raises HTTP 401 on invalid/expired token or missing token when `require_verified_identity=True`.
    """
    plain_secret = decrypt_identity_secret(getattr(service, "encrypted_identity_secret", None))
    raw_token = (x_syragent_identity or "").strip()

    if raw_token:
        if not plain_secret:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Dịch vụ chưa cấu hình khóa xác thực danh tính (Identity Secret).",
            )
        try:
            verified = verify_enterprise_identity_token(raw_token, plain_secret)
            return verified, plain_secret
        except IdentityVerificationError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc

    if getattr(service, "require_verified_identity", False):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "identity_required",
                "message": "Dịch vụ này yêu cầu xác thực danh tính người dùng (X-Syragent-Identity) trước khi trò chuyện.",
            },
        )

    return None, plain_secret


@router.post(
    "/{service_code}",
    response_model=RAGQueryResponse,
    summary="Ask a question to the AI Agent of a Service (Public Chat Widget endpoint)",
)
async def chat_with_service_agent(
    service_code: str,
    payload: RAGQueryRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    origin: Annotated[str | None, Header()] = None,
    referer: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
    x_syragent_identity: Annotated[str | None, Header(alias="X-Syragent-Identity")] = None,
):
    """
    Public Chat Endpoint:
      1. Resolves the Service by its unique slug `service_code`.
      2. Enforces active status (`is_active=True`).
      3. Validates Origin/Referer against `service.service_url` to prevent widget abuse.
      4. Executes RAG search on `knowledge_chunks` filtered by `agent_id`.
      5. Calls the LLM to generate an accurate, grounded answer with source citations.
    """
    # 0. Enforce per-IP + per-service sliding window rate limit before any DB/quota work
    _enforce_chat_rate_limit(request, service_code)

    # 1. Fetch Service with attached Agent
    query = (
        select(Service)
        .options(selectinload(Service.agent))
        .where(
            Service.code == service_code,
            Service.is_active.is_(True),
        )
    )
    result = await db.execute(query)
    service = result.scalar_one_or_none()

    if not service:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Service not found or is currently inactive.",
        )

    # 2. Check Origin Whitelist
    if not settings.is_development:
        if not _verify_origin_whitelist(origin, referer, service.service_url):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Request origin is not authorized to interact with this service widget.",
            )

    # 2.5. Verify Enterprise End-User Identity JWT (if provided or required)
    verified_user, identity_secret = _resolve_enterprise_identity(service, x_syragent_identity)

    # 3. Verify Agent configuration
    agent = service.agent
    if not agent:
        return RAGQueryResponse(
            answer="Dịch vụ này hiện chưa được kích hoạt Trợ lý AI. Vui lòng liên hệ quản trị viên.",
            sources=[],
        )

    # 3.5. Enforce monthly tenant & per-service quota
    allowed, quota_reason, _ = await check_quota_allowed(db, service.company_id, service.id)
    if not allowed:
        await record_usage(
            company_id=service.company_id,
            service_id=service.id,
            agent_id=agent.id,
            operation_type=UsageOperationType.CHAT_SYNC.value,
            llm_provider=agent.llm_provider,
            model_name=agent.model_name,
            status="quota_exceeded",
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=quota_reason or "Dịch vụ đã vượt quá hạn mức sử dụng AI trong tháng này.",
        )

    # 4. Run RAG Pipeline (with automatic Syragent dashboard or verified enterprise user context)
    user_ctx = await _build_authenticated_user_context(authorization, db, target_service=service)
    verified_ctx = format_verified_user_runtime_context(verified_user) if verified_user else ""
    ctx_parts = [p for p in (user_ctx, verified_ctx) if p]
    combined_ctx = "\n\n".join(ctx_parts) if ctx_parts else None

    try:
        answer, sources, traces = await answer_rag_query(
            db=db,
            agent=agent,
            service_name=service.name,
            query=payload.question,
            company_id=service.company_id,
            service_id=service.id,
            operation_type=UsageOperationType.CHAT_SYNC.value,
            runtime_context=combined_ctx,
            verified_user=verified_user,
            identity_secret=identity_secret,
            service_code=service.code,
        )
    except Exception as exc:
        if settings.is_development:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"RAG Inference failed: {str(exc)}",
            )
        return RAGQueryResponse(
            answer="Hệ thống đang bận hoặc gặp sự cố khi xử lý câu hỏi. Vui lòng thử lại sau.",
            sources=[],
            traces=None,
        )

    return RAGQueryResponse(
        answer=answer,
        sources=sources,
        traces=traces if settings.is_development else None,
    )


@router.post(
    "/{service_code}/stream",
    summary="Ask a question and receive real-time SSE stream tokens (Public Chat Widget streaming endpoint)",
)
async def chat_stream_with_service_agent(
    service_code: str,
    payload: RAGQueryRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    origin: Annotated[str | None, Header()] = None,
    referer: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
    x_syragent_identity: Annotated[str | None, Header(alias="X-Syragent-Identity")] = None,
):
    """
    Real-Time Streaming Chat Endpoint (Server-Sent Events):
      1. Resolves Service by unique slug `service_code`.
      2. Enforces active status (`is_active=True`).
      3. Validates Origin/Referer whitelist against `service.service_url` in production.
      4. Streams vector citations and LLM-generated tokens as SSE events.
    """
    # 0. Enforce per-IP + per-service sliding window rate limit before any DB/quota work
    _enforce_chat_rate_limit(request, service_code)

    # 1. Fetch Service with attached Agent
    query = (
        select(Service)
        .options(selectinload(Service.agent))
        .where(
            Service.code == service_code,
            Service.is_active.is_(True),
        )
    )
    result = await db.execute(query)
    service = result.scalar_one_or_none()

    if not service:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Service not found or is currently inactive.",
        )

    # 2. Check Origin Whitelist
    if not settings.is_development:
        if not _verify_origin_whitelist(origin, referer, service.service_url):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Request origin is not authorized to interact with this service widget.",
            )

    # 2.5. Verify Enterprise End-User Identity JWT (if provided or required)
    verified_user, identity_secret = _resolve_enterprise_identity(service, x_syragent_identity)

    # 3. Verify Agent configuration
    agent = service.agent
    if not agent:
        async def no_agent_stream():
            import json
            yield f"data: {json.dumps({'type': 'sources', 'sources': []})}\n\n"
            yield f"data: {json.dumps({'type': 'token', 'token': 'Dịch vụ này hiện chưa được kích hoạt Trợ lý AI. Vui lòng liên hệ quản trị viên.'})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"

        return StreamingResponse(
            no_agent_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # 3.5. Enforce monthly tenant & per-service quota
    allowed, quota_reason, _ = await check_quota_allowed(db, service.company_id, service.id)
    if not allowed:
        await record_usage(
            company_id=service.company_id,
            service_id=service.id,
            agent_id=agent.id,
            operation_type=UsageOperationType.CHAT_STREAM.value,
            llm_provider=agent.llm_provider,
            model_name=agent.model_name,
            status="quota_exceeded",
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=quota_reason or "Dịch vụ đã vượt quá hạn mức sử dụng AI trong tháng này.",
        )

    # 4. Manage Session and Conversation History (verified users lock to ext_user:{sub})
    if verified_user:
        visitor_id = verified_user.session_visitor_key
    else:
        visitor_id = _reject_reserved_anonymous_visitor_id(payload.visitor_id)
        if not visitor_id:
            import uuid as _uuid
            visitor_id = f"visitor_{_uuid.uuid4().hex[:12]}"

    # Find existing session for this (service_id, visitor_id)
    session_filters = [
        ConversationSession.service_id == service.id,
        ConversationSession.visitor_id == visitor_id,
    ]
    if verified_user is None:
        session_filters.append(ConversationSession.external_user_id.is_(None))
    session_stmt = (
        select(ConversationSession)
        .where(*session_filters)
        .order_by(ConversationSession.last_active_at.desc())
        .limit(1)
    )
    session_res = await db.execute(session_stmt)
    session = session_res.scalar_one_or_none()

    if not session:
        session = ConversationSession(
            service_id=service.id,
            visitor_id=visitor_id,
            external_user_id=verified_user.user_id if verified_user else None,
            external_user_name=verified_user.name if verified_user else None,
            external_user_email=verified_user.email if verified_user else None,
            external_user_role=verified_user.role if verified_user else None,
            title=payload.question[:120].strip(),
            status="active",
            message_count=1,
        )
        db.add(session)
        await db.flush()
    else:
        session.message_count += 1
        if verified_user:
            session.external_user_id = verified_user.user_id
            if verified_user.name:
                session.external_user_name = verified_user.name
            if verified_user.email:
                session.external_user_email = verified_user.email
            if verified_user.role:
                session.external_user_role = verified_user.role
        if not session.title or session.title.startswith("Khách #"):
            session.title = payload.question[:120].strip()

    # Load up to 24 recent messages: keep newest 6 in active chat_history,
    # and condense older turns into a zero-latency summary so long sessions don't lose early facts.
    history_stmt = (
        select(ChatMessageRecord)
        .where(ChatMessageRecord.session_id == session.id)
        .order_by(ChatMessageRecord.created_at.desc())
        .limit(24)
    )
    history_res = await db.execute(history_stmt)
    prior_records = list(reversed(history_res.scalars().all()))
    if len(prior_records) > 6:
        earlier_turns = [{"role": m.role, "content": m.content} for m in prior_records[:-6]]
        recent_records = prior_records[-6:]
    else:
        earlier_turns = []
        recent_records = prior_records
    chat_history = [{"role": m.role, "content": m.content} for m in recent_records]
    earlier_summary = summarize_earlier_turns(earlier_turns)

    # Save user message
    user_record = ChatMessageRecord(
        session_id=session.id,
        role="user",
        content=payload.question.strip(),
    )
    db.add(user_record)
    await db.commit()

    session_id = session.id

    # Async callback to persist assistant response when streaming finishes
    async def save_assistant_reply(
        full_text: str,
        cited_sources: list[str],
        traces: dict | None = None,
    ) -> str | None:
        if not full_text:
            return None
        from app.core.database import async_session_factory
        from sqlalchemy import update
        async with async_session_factory() as s_db:
            sources_json = [{"source": s} for s in cited_sources] if cited_sources else None
            assistant_record = ChatMessageRecord(
                session_id=session_id,
                role="assistant",
                content=full_text,
                sources=sources_json,
                traces=traces,
            )
            s_db.add(assistant_record)
            sess_update = (
                update(ConversationSession)
                .where(ConversationSession.id == session_id)
                .values(
                    message_count=ConversationSession.message_count + 1,
                    last_active_at=func.now(),
                )
            )
            await s_db.execute(sess_update)
            await s_db.commit()
            return str(assistant_record.id)

    # 5. Stream RAG Pipeline (with automatic dashboard user context, verified enterprise user & summary)
    user_ctx = await _build_authenticated_user_context(authorization, db, target_service=service)
    verified_ctx = format_verified_user_runtime_context(verified_user) if verified_user else ""
    runtime_ctx_parts = [p for p in (user_ctx, verified_ctx, earlier_summary) if p]
    combined_runtime_ctx = "\n\n".join(runtime_ctx_parts) if runtime_ctx_parts else None

    return StreamingResponse(
        stream_rag_query(
            db=None,  # opens its own short-lived session inside generator (request db closes before streaming)
            agent=agent,
            service_name=service.name,
            query=payload.question,
            chat_history=chat_history,
            on_complete=save_assistant_reply,
            company_id=service.company_id,
            service_id=service.id,
            operation_type=UsageOperationType.CHAT_STREAM.value,
            runtime_context=combined_runtime_ctx,
            verified_user=verified_user,
            identity_secret=identity_secret,
            service_code=service.code,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get(
    "/{service_code}/history",
    response_model=VisitorHistoryResponse,
    summary="Public endpoint: Get message history for a visitor",
)
async def get_visitor_chat_history(
    service_code: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    visitor_id: str = "",
    origin: Annotated[str | None, Header()] = None,
    referer: Annotated[str | None, Header()] = None,
    x_syragent_identity: Annotated[str | None, Header(alias="X-Syragent-Identity")] = None,
):
    """
    Public endpoint for widget.js to restore previous conversation messages
    when returning to the site (cross-device when X-Syragent-Identity JWT is provided).
    """
    query = select(Service).where(Service.code == service_code)
    result = await db.execute(query)
    service = result.scalar_one_or_none()

    if not service or not service.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Service not found or inactive.",
        )

    if not _verify_origin_whitelist(origin, referer, service.service_url):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Domain not whitelisted.",
        )

    verified_user, _ = _resolve_enterprise_identity(service, x_syragent_identity)
    effective_visitor_id = (
        verified_user.session_visitor_key
        if verified_user
        else _reject_reserved_anonymous_visitor_id(visitor_id)
    )

    if not effective_visitor_id:
        return VisitorHistoryResponse(session_id=None, status="active", messages=[])

    hist_filters = [
        ConversationSession.service_id == service.id,
        ConversationSession.visitor_id == effective_visitor_id,
    ]
    if verified_user is None:
        hist_filters.append(ConversationSession.external_user_id.is_(None))
    session_stmt = (
        select(ConversationSession)
        .options(selectinload(ConversationSession.messages))
        .where(*hist_filters)
        .order_by(ConversationSession.last_active_at.desc())
        .limit(1)
    )
    session_res = await db.execute(session_stmt)
    session = session_res.scalar_one_or_none()

    if not session:
        return VisitorHistoryResponse(session_id=None, status="active", messages=[])

    sorted_messages = sorted(session.messages, key=lambda m: m.created_at)
    return VisitorHistoryResponse(
        session_id=session.id,
        status=session.status,
        messages=[
            ChatMessageResponse(
                id=m.id,
                session_id=m.session_id,
                role=m.role,
                content=m.content,
                sources=m.sources,
                feedback=m.feedback,
                created_at=m.created_at,
            )
            for m in sorted_messages
        ],
    )


@router.post(
    "/{service_code}/messages/{message_id}/feedback",
    response_model=MessageFeedbackResponse,
    summary="Public endpoint: Submit thumbs-up / thumbs-down feedback on an assistant reply",
)
async def submit_message_feedback(
    service_code: str,
    message_id: uuid.UUID,
    payload: MessageFeedbackRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    origin: Annotated[str | None, Header()] = None,
    referer: Annotated[str | None, Header()] = None,
    x_syragent_identity: Annotated[str | None, Header(alias="X-Syragent-Identity")] = None,
):
    """
    Allow widget visitors to rate an assistant message ('up', 'down', or null to clear).
    Strictly validates service status, Origin whitelist (in production), and visitor/verified ownership.
    """
    _enforce_chat_rate_limit(request, service_code)

    svc_res = await db.execute(select(Service).where(Service.code == service_code))
    service = svc_res.scalar_one_or_none()
    if not service or not service.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Service not found or inactive.",
        )

    if not settings.is_development:
        if not _verify_origin_whitelist(origin, referer, service.service_url):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Domain not whitelisted.",
            )

    verified_user, _ = _resolve_enterprise_identity(service, x_syragent_identity)
    effective_visitor_id = (
        verified_user.session_visitor_key
        if verified_user
        else _reject_reserved_anonymous_visitor_id(payload.visitor_id)
    )
    if not effective_visitor_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing visitor_id or X-Syragent-Identity.",
        )

    fb_filters = [
        ChatMessageRecord.id == message_id,
        ConversationSession.service_id == service.id,
        ConversationSession.visitor_id == effective_visitor_id,
        ChatMessageRecord.role == "assistant",
    ]
    if verified_user is None:
        fb_filters.append(ConversationSession.external_user_id.is_(None))
    msg_stmt = (
        select(ChatMessageRecord)
        .join(ConversationSession, ChatMessageRecord.session_id == ConversationSession.id)
        .where(*fb_filters)
    )
    msg_res = await db.execute(msg_stmt)
    msg = msg_res.scalar_one_or_none()
    if not msg:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Message not found for this visitor session.",
        )

    msg.feedback = payload.feedback
    await db.commit()

    return MessageFeedbackResponse(message_id=msg.id, feedback=msg.feedback)


@router.get(
    "/{service_code}/config",
    summary="Public endpoint: Get Widget visual configuration for a Service",
)
async def get_widget_config(
    service_code: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    origin: Annotated[str | None, Header()] = None,
    referer: Annotated[str | None, Header()] = None,
):
    """
    Public configuration endpoint for widget.js.
    Returns theme colors, greeting, avatar, title, and starter prompts.
    """
    query = select(Service).where(Service.code == service_code)
    result = await db.execute(query)
    service = result.scalar_one_or_none()

    if not service or not service.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Service not found or is currently paused.",
        )

    # Origin verification
    if not _verify_origin_whitelist(origin, referer, service.service_url):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Domain not whitelisted for this service.",
        )

    # Setup Center: record widget install (throttled to 1 write / 10 min per service)
    await _record_widget_seen(db, service, origin or referer)

    default_cfg = {
        "agent_name": service.name or "Trợ Lý AI",
        "avatar_type": "emoji",
        "avatar_value": "🤖",
        "primary_color": "#0284c7",
        "subtitle": "Trực tuyến • Phản hồi 24/7",
        "greeting": f"Xin chào Quý khách! 👋 Em là Trợ lý AI của {service.name}. Quý khách cần hỗ trợ thông tin gì ạ?",
        "position": "right",
        "starter_prompts": ["Báo giá dịch vụ", "Chính sách bảo hành", "Liên hệ tư vấn viên"],
    }

    cfg = service.widget_config or {}
    merged = {**default_cfg, **cfg}

    return {
        "service_code": service.code,
        "service_name": service.name,
        "is_active": service.is_active,
        "widget_config": merged,
    }


