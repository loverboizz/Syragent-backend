"""
Service Management Endpoints (Multi-Tenant & Service-Scope Enforced).

Handles:
  - POST   /api/v1/services/                           : Create a new Service (service:create)
  - GET    /api/v1/services/                           : List Services within caller's scope
  - GET    /api/v1/services/stats                      : Aggregated dashboard stats within caller's scope
  - GET    /api/v1/services/{service_id}               : Get Service details with attached AI Agent
  - PATCH  /api/v1/services/{service_id}               : Update Service details (service:update)
  - PATCH  /api/v1/services/{service_id}/widget-config : Update Widget appearance (widget:update)
  - DELETE /api/v1/services/{service_id}               : Deactivate / soft-delete Service (service:delete)
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.deps import (
    apply_service_scope_filter,
    get_current_active_user,
    require_permissions,
    verify_service_access,
)
from app.core.permissions import (
    PermissionCode,
    SERVICE_ACCESS_PERMISSIONS,
    ServiceScopeMode,
)
from app.models.agent import Agent
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.service import Service
from app.models.user import User, UserRole
from app.models.user_permission import UserServiceScope
from app.schemas.service import (
    ServiceCreate,
    ServiceDetailResponse,
    ServiceIdentityConfigResponse,
    ServiceIdentityVerifyRequest,
    ServiceIdentityVerifyResponse,
    ServiceResponse,
    ServiceUpdate,
    ServiceWidgetConfigUpdate,
)
from app.services.identity_service import (
    decrypt_identity_secret,
    encrypt_identity_secret,
    generate_identity_secret,
    inspect_enterprise_identity_token,
)

router = APIRouter(prefix="/services", tags=["Services"])


@router.post(
    "/",
    response_model=ServiceResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new Service",
)
async def create_service(
    payload: ServiceCreate,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.SERVICE_CREATE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Create a new Service for the authenticated company:
      - Validates unique service code
      - Enforces service_url format for CORS whitelisting
      - Associates service with current_user.company_id
      - If creator is a SELECTED-scope Sub-Admin, auto-grants them scope for the newly created service
    """
    # 1. Check if unique code is already taken
    existing_code = await db.execute(
        select(Service).where(Service.code == payload.code)
    )
    if existing_code.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Service code '{payload.code}' is already taken.",
        )

    # 2. Create Service (auto-generate per-service encrypted identity signing secret)
    service = Service(
        company_id=current_user.company_id,
        name=payload.name,
        code=payload.code,
        service_url=str(payload.service_url),
        is_active=payload.is_active,
        widget_config=payload.widget_config.model_dump(exclude_none=True) if payload.widget_config else {},
        encrypted_identity_secret=encrypt_identity_secret(generate_identity_secret()),
        require_verified_identity=False,
    )
    db.add(service)
    await db.flush()

    # 3. Auto-scope creator if they operate in SELECTED mode
    if (
        current_user.role != UserRole.SUPER_ADMIN
        and current_user.service_scope_mode == ServiceScopeMode.SELECTED.value
    ):
        db.add(UserServiceScope(user_id=current_user.id, service_id=service.id))
        await db.flush()

    await db.refresh(service)
    return service


@router.get(
    "/",
    response_model=list[ServiceDetailResponse],
    summary="List Services accessible to the current user",
)
async def list_services(
    current_user: Annotated[
        User,
        Depends(require_permissions(*SERVICE_ACCESS_PERMISSIONS, require_all=False)),
    ],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """List services belonging to the caller's company, filtered by their Service Scope."""
    query = (
        select(Service)
        .options(selectinload(Service.agent))
        .where(Service.company_id == current_user.company_id)
        .order_by(Service.created_at.desc())
    )
    query = apply_service_scope_filter(query, current_user, Service.id)
    result = await db.execute(query)
    return result.scalars().all()


@router.get(
    "/stats",
    summary="Get aggregated statistics for overview dashboard",
)
async def get_services_stats(
    current_user: Annotated[User, Depends(get_current_active_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Returns aggregated metrics scoped strictly to the services accessible by the user:
    - total_services
    - active_services
    - configured_agents
    - total_chunks
    """
    if (
        current_user.role != UserRole.SUPER_ADMIN
        and not (current_user.permission_codes & SERVICE_ACCESS_PERMISSIONS)
    ):
        return {
            "total_services": 0,
            "active_services": 0,
            "configured_agents": 0,
            "total_chunks": 0,
        }

    cid = current_user.company_id

    # 1. Total and active services
    srv_query = select(
        func.count(Service.id).label("total"),
        func.count(Service.id).filter(Service.is_active == True).label("active"),
    ).where(Service.company_id == cid)
    srv_query = apply_service_scope_filter(srv_query, current_user, Service.id)
    srv_res = await db.execute(srv_query)
    total_srv, active_srv = srv_res.one()

    # 2. Configured agents
    agent_query = (
        select(func.count(Agent.id))
        .join(Service, Agent.service_id == Service.id)
        .where(Service.company_id == cid)
    )
    agent_query = apply_service_scope_filter(agent_query, current_user, Service.id)
    agent_res = await db.execute(agent_query)
    total_agents = agent_res.scalar() or 0

    # 3. Total chunks
    chunk_query = (
        select(func.count(KnowledgeChunk.id))
        .join(Agent, KnowledgeChunk.agent_id == Agent.id)
        .join(Service, Agent.service_id == Service.id)
        .where(Service.company_id == cid)
    )
    chunk_query = apply_service_scope_filter(chunk_query, current_user, Service.id)
    chunk_res = await db.execute(chunk_query)
    total_chunks = chunk_res.scalar() or 0

    return {
        "total_services": total_srv or 0,
        "active_services": active_srv or 0,
        "configured_agents": total_agents,
        "total_chunks": total_chunks,
    }


@router.get(
    "/{service_id}",
    response_model=ServiceDetailResponse,
    summary="Get Service details and attached AI Agent",
)
async def get_service(
    service_id: uuid.UUID,
    current_user: Annotated[
        User,
        Depends(require_permissions(*SERVICE_ACCESS_PERMISSIONS, require_all=False)),
    ],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Retrieve service details including its dedicated AI Agent (if configured).
    Enforces both tenant isolation and per-user service scope.
    """
    return await verify_service_access(service_id, current_user, db, load_agent=True)


@router.patch(
    "/{service_id}",
    response_model=ServiceResponse,
    summary="Update Service details",
)
async def update_service(
    service_id: uuid.UUID,
    payload: ServiceUpdate,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.SERVICE_UPDATE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Update service name, code, service_url, active status, or widget config."""
    service = await verify_service_access(service_id, current_user, db)

    # Check code uniqueness if being changed
    if payload.code and payload.code != service.code:
        existing_code = await db.execute(
            select(Service).where(
                Service.code == payload.code,
                Service.id != service_id,
            )
        )
        if existing_code.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Service code '{payload.code}' is already in use.",
            )
        service.code = payload.code

    if payload.name is not None:
        service.name = payload.name
    if payload.service_url is not None:
        service.service_url = str(payload.service_url)
    if payload.is_active is not None:
        service.is_active = payload.is_active
    if payload.widget_config is not None:
        service.widget_config = payload.widget_config.model_dump(exclude_none=True)
    if payload.require_verified_identity is not None:
        service.require_verified_identity = payload.require_verified_identity

    await db.flush()
    await db.refresh(service)

    return service


@router.get(
    "/{service_id}/identity-config",
    response_model=ServiceIdentityConfigResponse,
    summary="Get or lazily initialize per-service Enterprise Identity Secret",
)
async def get_service_identity_config(
    service_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.SERVICE_UPDATE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Return the decrypted HS256/HMAC `identity_secret` and `require_verified_identity` flag
    for this Service. Lazily generates and persists a secret for legacy Services created
    before Enterprise User Identity was enabled.
    """
    service = await verify_service_access(service_id, current_user, db)
    plain_secret = decrypt_identity_secret(service.encrypted_identity_secret)
    if not plain_secret:
        plain_secret = generate_identity_secret()
        service.encrypted_identity_secret = encrypt_identity_secret(plain_secret)
        await db.flush()

    return ServiceIdentityConfigResponse(
        service_id=service.id,
        service_code=service.code,
        identity_secret=plain_secret,
        require_verified_identity=bool(service.require_verified_identity),
    )


@router.post(
    "/{service_id}/identity-config/verify-token",
    response_model=ServiceIdentityVerifyResponse,
    summary="Diagnose a pasted enterprise identity JWT (stateless, token is never stored)",
)
async def verify_service_identity_token(
    service_id: uuid.UUID,
    payload: ServiceIdentityVerifyRequest,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.SERVICE_UPDATE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    service = await verify_service_access(service_id, current_user, db)
    plain_secret = decrypt_identity_secret(service.encrypted_identity_secret)
    return ServiceIdentityVerifyResponse(**inspect_enterprise_identity_token(payload.token, plain_secret))


@router.get(
    "/{service_id}/llm-health",
    summary="Runtime LLM routing health (Google direct vs OpenRouter fallback)",
)
async def get_service_llm_health(
    service_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.SERVICE_UPDATE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    from app.services.rag_service import get_llm_runtime_health

    await verify_service_access(service_id, current_user, db)
    return get_llm_runtime_health()


@router.get(
    "/{service_id}/setup-status",
    summary="Setup Center: auto-detected onboarding checklist for this service",
)
async def get_service_setup_status(
    service_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.SERVICE_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    from app.models.agent_tool import AgentTool
    from app.models.conversation import ConversationSession
    from app.models.usage import UsageLog, UsageOperationType

    service = await verify_service_access(service_id, current_user, db)
    agent = (await db.execute(select(Agent).where(Agent.service_id == service.id))).scalar_one_or_none()

    chunk_count = 0
    identity_tools: list[str] = []
    if agent is not None:
        chunk_count = (await db.execute(
            select(func.count(KnowledgeChunk.id)).where(
                KnowledgeChunk.agent_id == agent.id, KnowledgeChunk.is_active.is_(True)
            )
        )).scalar_one()
        tools = (await db.execute(
            select(AgentTool).where(AgentTool.agent_id == agent.id, AgentTool.is_active.is_(True))
        )).scalars().all()
        identity_tools = [t.name for t in tools if "{{$user_" in (t.endpoint_url or "")]

    session_count = (await db.execute(
        select(func.count(ConversationSession.id)).where(ConversationSession.service_id == service.id)
    )).scalar_one()
    verified_count = (await db.execute(
        select(func.count(ConversationSession.id)).where(
            ConversationSession.service_id == service.id,
            ConversationSession.external_user_id.is_not(None),
        )
    )).scalar_one()
    tool_success = (await db.execute(
        select(func.count(UsageLog.id)).where(
            UsageLog.service_id == service.id,
            UsageLog.operation_type == UsageOperationType.REACT_LOOP.value,
            UsageLog.status == "success",
        )
    )).scalar_one()

    last_seen = service.widget_last_seen_at
    steps = [
        {"key": "knowledge", "done": chunk_count > 0, "detail": f"{chunk_count} đoạn tri thức đang bật"},
        {
            "key": "widget",
            "done": last_seen is not None,
            "detail": (
                f"Phát hiện trên {service.widget_last_seen_origin} lúc {last_seen.isoformat()}"
                if last_seen else "Chưa phát hiện widget được tải từ website trong whitelist"
            ),
        },
        {"key": "first_chat", "done": session_count > 0, "detail": f"{session_count} cuộc trò chuyện"},
        {"key": "identity", "done": verified_count > 0, "detail": f"{verified_count} phiên đã xác thực người dùng"},
        {
            "key": "identity_tool",
            "done": bool(identity_tools) and tool_success > 0,
            "detail": (
                f"Tool cá nhân hóa: {', '.join(identity_tools)}" if identity_tools
                else "Chưa có tool nào dùng {{$user_id}}"
            ),
        },
    ]

    warnings: list[str] = []
    if identity_tools and verified_count == 0:
        warnings.append(
            "Có tool dùng {{$user_id}} nhưng chưa nhận được identity token hợp lệ nào. "
            "Khách sẽ không tra cứu được dữ liệu cá nhân cho đến khi website gọi SyragentWidget.identify()."
        )
    if service.require_verified_identity and verified_count == 0 and session_count == 0:
        warnings.append("Đang bật Strict mode: mọi khách chưa có JWT hợp lệ sẽ bị từ chối (401).")
    if not service.is_active:
        warnings.append("Dịch vụ đang tạm dừng: widget sẽ báo 'Service not found or is currently inactive'.")

    return {
        "service_id": str(service.id),
        "service_code": service.code,
        "service_url": service.service_url,
        "require_verified_identity": bool(service.require_verified_identity),
        "steps": steps,
        "warnings": warnings,
    }


@router.get(
    "/{service_id}/ai-kit.zip",
    summary="Download AI Agent integration kit (SKILL.md + AGENTS.md), never contains secrets",
)
async def download_service_ai_kit(
    service_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.SERVICE_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
    request: Request,
    level: int = 2,
):
    from fastapi.responses import Response

    from app.services.integration_docs import build_ai_kit_zip

    service = await verify_service_access(service_id, current_user, db)
    api_base = str(request.base_url).rstrip("/")
    if request.headers.get("x-forwarded-proto") == "https" and api_base.startswith("http://"):
        api_base = "https://" + api_base[len("http://"):]
    data = build_ai_kit_zip(
        service_code=service.code,
        service_name=service.name,
        service_url=service.service_url,
        api_base=api_base,
        level=2 if level != 1 else 1,
    )
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="syragent-ai-kit-{service.code}.zip"'},
    )


@router.post(
    "/{service_id}/identity-secret/rotate",
    response_model=ServiceIdentityConfigResponse,
    summary="Rotate per-service Enterprise Identity Secret (invalidates prior JWTs)",
)
async def rotate_service_identity_secret(
    service_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.SERVICE_UPDATE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Generate a brand-new 256-bit `identity_secret` for this Service.
    All enterprise identity JWTs signed with the previous secret immediately become invalid.
    """
    service = await verify_service_access(service_id, current_user, db)
    new_secret = generate_identity_secret()
    service.encrypted_identity_secret = encrypt_identity_secret(new_secret)
    await db.flush()

    return ServiceIdentityConfigResponse(
        service_id=service.id,
        service_code=service.code,
        identity_secret=new_secret,
        require_verified_identity=bool(service.require_verified_identity),
    )


@router.patch(
    "/{service_id}/widget-config",
    response_model=ServiceResponse,
    summary="Update Service Widget appearance configuration",
)
async def update_service_widget_config(
    service_id: uuid.UUID,
    payload: ServiceWidgetConfigUpdate,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.WIDGET_UPDATE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Dedicated endpoint for customizing Chat Widget appearance (colors, greeting, avatar, prompts)
    without granting access to modify service_url whitelist, slug, or active status.
    """
    service = await verify_service_access(service_id, current_user, db)
    service.widget_config = payload.widget_config.model_dump(exclude_none=True)
    await db.flush()
    await db.refresh(service)
    return service


@router.delete(
    "/{service_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Deactivate Service",
)
async def deactivate_service(
    service_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.SERVICE_DELETE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Soft-delete / deactivate a Service.
    Widgets embedded on external landing pages will be denied access.
    """
    service = await verify_service_access(service_id, current_user, db)
    service.is_active = False
    await db.flush()
    return None
