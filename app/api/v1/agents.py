"""
AI Agent Management Endpoints.

Handles:
  - GET   /api/v1/agents/models         : List available Syragent Managed AI models
  - POST  /api/v1/agents/               : Configure Agent for a Service (1-to-1)
  - GET   /api/v1/agents/by-service/{id}: Retrieve Agent configured for a Service
  - PATCH /api/v1/agents/{agent_id}     : Update managed LLM configuration
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import (
    require_permissions,
    verify_agent_access,
    verify_service_access,
)
from app.core.permissions import PermissionCode
from app.models.agent import Agent, AITier
from app.models.usage import UsageOperationType
from app.models.user import User
from app.schemas.agent import AgentCreate, AgentResponse, AgentUpdate
from app.schemas.document import RAGQueryRequest, RAGQueryResponse
from app.services.rag_service import answer_rag_query
from app.services.usage_service import check_quota_allowed, record_usage

router = APIRouter(prefix="/agents", tags=["Agents"])

MANAGED_MODELS_CATALOG = [
    {
        "provider": "google",
        "provider_label": "Google DeepMind",
        "model_name": "models/gemini-3.6-flash",
        "display_name": "Gemini 3.6 Flash",
        "badge": "Mặc định • Tốc độ cao",
        "description": "Tối ưu cho hội thoại RAG thời gian thực và thực thi ReAct Action Gateway độ trễ cực thấp.",
    },
    {
        "provider": "google",
        "provider_label": "Google DeepMind",
        "model_name": "models/gemini-3.1-pro-preview",
        "display_name": "Gemini 3.1 Pro",
        "badge": "Suy luận chuyên sâu",
        "description": "Phân tích tài liệu kỹ thuật dài, suy luận đa bước phức tạp và độ chính xác ngữ nghĩa cao.",
    },
    {
        "provider": "openai",
        "provider_label": "OpenAI",
        "model_name": "gpt-4o-mini",
        "display_name": "GPT-4o Mini",
        "badge": "Phản hồi nhanh",
        "description": "Mô hình gọn nhẹ của OpenAI, phản hồi mượt mà cho các tác vụ chăm sóc khách hàng đa ngôn ngữ.",
    },
    {
        "provider": "openai",
        "provider_label": "OpenAI",
        "model_name": "gpt-4o",
        "display_name": "GPT-4o Flagship",
        "badge": "Đa năng cao cấp",
        "description": "Mô hình flagship của OpenAI với khả năng tổng hợp thông tin và tuân thủ chỉ thị xuất sắc.",
    },
    {
        "provider": "anthropic",
        "provider_label": "Anthropic",
        "model_name": "claude-3-5-sonnet-latest",
        "display_name": "Claude 3.5 Sonnet",
        "badge": "Văn phong tự nhiên",
        "description": "Nổi bật với văn phong tư vấn tự nhiên, lịch sự và bám sát tuyệt đối ngữ cảnh tài liệu.",
    },
    {
        "provider": "deepseek",
        "provider_label": "DeepSeek AI",
        "model_name": "deepseek-chat",
        "display_name": "DeepSeek V3",
        "badge": "Hiệu năng cao",
        "description": "Mô hình ngôn ngữ lớn thế hệ mới tối ưu cho bài toán phân tích dữ liệu và hỏi đáp nghiệp vụ.",
    },
]


@router.get(
    "/models",
    summary="List available Syragent Managed AI models",
)
async def list_managed_models():
    """Return the curated catalog of LLM models managed by Syragent."""
    return MANAGED_MODELS_CATALOG


@router.post(
    "/",
    response_model=AgentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Configure an AI Agent for a Service",
)
async def create_agent(
    payload: AgentCreate,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.AGENT_CONFIGURE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Initialize and link a managed AI Agent to a Service (enforcing 1-to-1):
      - Verifies tenant ownership and user's Service Scope
      - Verifies that the Service does not already have an Agent configured
      - Uses Syragent Managed AI infrastructure
    """
    # 1. Verify Service belongs to tenant & user's Service Scope
    await verify_service_access(payload.service_id, current_user, db)

    # 2. Check 1-to-1 relationship constraint
    existing_agent = await db.execute(
        select(Agent).where(Agent.service_id == payload.service_id)
    )
    if existing_agent.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Service already has an AI Agent configured. Use PATCH to update it.",
        )

    # 3. Create Agent on Syragent Managed AI infrastructure
    agent = Agent(
        service_id=payload.service_id,
        llm_provider=payload.llm_provider,
        model_name=payload.model_name,
        system_prompt=(payload.system_prompt or "").strip() or None,
        temperature=payload.temperature,
        ai_tier=AITier.FREE,
        encrypted_api_key=None,
    )
    db.add(agent)
    await db.flush()
    await db.refresh(agent)

    return agent


@router.get(
    "/by-service/{service_id}",
    response_model=AgentResponse,
    summary="Get AI Agent configured for a Service",
)
async def get_agent_by_service(
    service_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.AGENT_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Retrieve the AI Agent associated with a specific service."""
    await verify_service_access(service_id, current_user, db)

    agent_query = select(Agent).where(Agent.service_id == service_id)
    agent_res = await db.execute(agent_query)
    agent = agent_res.scalar_one_or_none()

    if not agent:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No AI Agent has been configured for this Service yet.",
        )

    return agent


@router.patch(
    "/{agent_id}",
    response_model=AgentResponse,
    summary="Update Agent managed LLM configuration",
)
async def update_agent(
    agent_id: uuid.UUID,
    payload: AgentUpdate,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.AGENT_CONFIGURE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Update managed LLM provider and model name for an Agent.
    """
    _, agent = await verify_agent_access(agent_id, current_user, db)

    if payload.llm_provider is not None:
        agent.llm_provider = payload.llm_provider
    if payload.model_name is not None:
        agent.model_name = payload.model_name
    if "system_prompt" in payload.model_fields_set:
        agent.system_prompt = (payload.system_prompt or "").strip() or None
    if payload.temperature is not None:
        agent.temperature = payload.temperature

    # Ensure managed defaults
    agent.ai_tier = AITier.FREE
    agent.encrypted_api_key = None

    await db.flush()
    await db.refresh(agent)

    return agent


@router.post(
    "/{agent_id}/test-chat",
    response_model=RAGQueryResponse,
    summary="Test chat with an Agent directly from Dashboard Playground",
)
async def test_chat_with_agent(
    agent_id: uuid.UUID,
    payload: RAGQueryRequest,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.AGENT_TEST))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Authenticated endpoint for testing an Agent's RAG + ReAct response
    directly inside the Admin Dashboard without origin whitelist restrictions.
    """
    service, agent = await verify_agent_access(agent_id, current_user, db)

    allowed, quota_reason, _ = await check_quota_allowed(db, service.company_id, service.id)
    if not allowed:
        await record_usage(
            company_id=service.company_id,
            service_id=service.id,
            agent_id=agent.id,
            operation_type=UsageOperationType.PLAYGROUND.value,
            llm_provider=agent.llm_provider,
            model_name=agent.model_name,
            status="quota_exceeded",
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=quota_reason or "Doanh nghiệp đã vượt hạn mức sử dụng AI trong tháng này.",
        )

    history_dicts = (
        [{"role": m.role, "content": m.content} for m in payload.chat_history]
        if payload.chat_history
        else None
    )

    try:
        answer, sources, trace_dict = await answer_rag_query(
            db=db,
            agent=agent,
            service_name=service.name,
            query=payload.question,
            chat_history=history_dicts,
            company_id=service.company_id,
            service_id=service.id,
            operation_type=UsageOperationType.PLAYGROUND.value,
        )
        return RAGQueryResponse(
            answer=answer,
            sources=sources,
            traces=trace_dict,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

