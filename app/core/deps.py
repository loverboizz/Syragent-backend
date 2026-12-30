"""
FastAPI Dependencies for Authentication & Granular Authorization.

Provides reusable dependencies and resource-scoping helpers:
  - get_current_user: extracts & validates JWT (including token_version), eager-loads permissions & service scopes
  - get_current_active_user: ensures the account is not deactivated
  - require_super_admin: restricts route access exclusively to SUPER_ADMIN role
  - require_permissions: enforces granular `<module>:<action>` permissions (SUPER_ADMIN always passes)
  - user_can_access_service / verify_service_access / verify_agent_access / apply_service_scope_filter:
    enforces multi-tenant + per-user service-level scope isolation
"""

import uuid
from typing import Annotated, Callable

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.permissions import PermissionCode, ServiceScopeMode
from app.core.security import decode_access_token
from app.models.agent import Agent
from app.models.service import Service
from app.models.user import User, UserRole

# OAuth2 scheme for Swagger UI token integration
oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="/api/v1/auth/login",
    auto_error=True,
)


async def get_current_user(
    token: Annotated[str, Depends(oauth2_scheme)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User:
    """
    Extract JWT from Bearer header, validate signature/expiration & token_version,
    and fetch the User along with their permissions and service scopes.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    payload = decode_access_token(token)
    if payload is None:
        raise credentials_exception

    user_id_str: str | None = payload.get("sub")
    if not user_id_str:
        raise credentials_exception

    try:
        user_uuid = uuid.UUID(user_id_str)
    except ValueError:
        raise credentials_exception

    query = (
        select(User)
        .options(
            selectinload(User.user_permissions),
            selectinload(User.service_scopes),
        )
        .where(User.id == user_uuid)
    )
    result = await db.execute(query)
    user = result.scalar_one_or_none()

    if user is None:
        raise credentials_exception

    token_tv = payload.get("tv")
    if token_tv is None:
        raise credentials_exception
    try:
        if int(token_tv) != int(user.token_version):
            raise credentials_exception
    except (TypeError, ValueError):
        raise credentials_exception

    return user


async def get_current_active_user(
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """Ensure the user's account has not been deactivated."""
    if not current_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account has been deactivated. Please contact your Super Admin.",
        )
    return current_user


async def require_super_admin(
    current_user: Annotated[User, Depends(get_current_active_user)],
) -> User:
    """Ensure the current active user has the SUPER_ADMIN role."""
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access forbidden: SUPER_ADMIN role required.",
        )
    return current_user


def require_permissions(
    *required_perms: str | PermissionCode,
    require_all: bool = True,
) -> Callable:
    """
    Dependency factory enforcing granular per-user permissions.
    SUPER_ADMIN always bypasses permission checks.
    """
    normalized: set[str] = {
        p.value if isinstance(p, PermissionCode) else str(p)
        for p in required_perms
    }

    async def _checker(
        current_user: Annotated[User, Depends(get_current_active_user)],
    ) -> User:
        if current_user.role == UserRole.SUPER_ADMIN:
            return current_user

        user_perms = current_user.permission_codes
        if require_all:
            missing = sorted(normalized - user_perms)
            if missing:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Bạn không có quyền thực hiện thao tác này (thiếu quyền: {', '.join(missing)}).",
                )
        else:
            if not (user_perms & normalized):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Bạn không có quyền truy cập chức năng này.",
                )

        return current_user

    return _checker


def user_can_access_service(user: User, service_id: uuid.UUID) -> bool:
    """Check whether the user's service scope includes `service_id`."""
    if user.role == UserRole.SUPER_ADMIN or user.service_scope_mode == ServiceScopeMode.ALL.value:
        return True
    allowed = user.allowed_service_ids
    return allowed is not None and service_id in allowed


def apply_service_scope_filter(stmt, user: User, service_id_col=Service.id):
    """Restrict a SQLAlchemy SELECT statement to the user's allowed services when in SELECTED mode."""
    allowed = user.allowed_service_ids
    if allowed is None:
        return stmt
    if not allowed:
        # User is in SELECTED mode with zero assigned services -> return empty set
        return stmt.where(False)
    return stmt.where(service_id_col.in_(allowed))


async def verify_service_access(
    service_id: uuid.UUID,
    user: User,
    db: AsyncSession,
    *,
    load_agent: bool = False,
) -> Service:
    """
    Verify that a Service exists in the user's company AND falls within the user's Service Scope.
    Raises 404 if not in tenant, 403 if outside user's assigned services.
    """
    query = select(Service).where(
        Service.id == service_id,
        Service.company_id == user.company_id,
    )
    if load_agent:
        query = query.options(selectinload(Service.agent))

    result = await db.execute(query)
    service = result.scalar_one_or_none()
    if not service:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dịch vụ không tồn tại trong tổ chức của bạn.",
        )

    if not user_can_access_service(user, service.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bạn không được phân quyền truy cập dịch vụ này.",
        )

    return service


async def verify_agent_access(
    agent_id: uuid.UUID,
    user: User,
    db: AsyncSession,
) -> tuple[Service, Agent]:
    """
    Verify that an Agent belongs to a Service in the user's company AND within the user's Service Scope.
    Returns (service, agent).
    """
    query = (
        select(Agent, Service)
        .join(Service, Agent.service_id == Service.id)
        .where(
            Agent.id == agent_id,
            Service.company_id == user.company_id,
        )
    )
    row = (await db.execute(query)).first()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent không tồn tại trong tổ chức của bạn.",
        )

    agent, service = row
    if not user_can_access_service(user, service.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bạn không được phân quyền truy cập AI Agent của dịch vụ này.",
        )

    return service, agent
