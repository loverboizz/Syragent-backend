"""
User & Per-User Permission Management Endpoints (Multi-Tenant Scoped).

Allows:
  - GET    /api/v1/users/permissions-catalog : List all 24 granular permissions grouped by module
  - GET    /api/v1/users/                    : List all users in caller's company (user:read)
  - POST   /api/v1/users/                    : Create a Sub-Admin with direct permissions & service scope (user:create)
  - PATCH  /api/v1/users/{user_id}           : Update Sub-Admin profile, permissions, service scope, password (user:update)
  - PATCH  /api/v1/users/{user_id}/status    : Activate / deactivate a Sub-Admin (user:update)
  - DELETE /api/v1/users/{user_id}           : Delete a Sub-Admin account (user:delete)
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.deps import get_current_active_user, require_permissions
from app.core.permissions import (
    PERMISSION_CATALOG,
    PermissionCode,
    ServiceScopeMode,
)
from app.core.security import hash_password
from app.models.service import Service
from app.models.user import User, UserRole
from app.models.user_permission import UserPermission, UserServiceScope
from app.schemas.user import (
    PermissionDefinitionResponse,
    SubAdminCreate,
    SubAdminUpdate,
    UserResponse,
    UserStatusUpdate,
)

router = APIRouter(prefix="/users", tags=["Users"])


def _validate_grant_anti_escalation(
    actor: User,
    requested_permissions: set[str],
    requested_scope_mode: ServiceScopeMode,
    requested_service_ids: set[uuid.UUID],
) -> None:
    """
    Enforce anti-privilege-escalation invariants when a Sub-Admin with user:create/user:update
    manages another Sub-Admin:
      1. Cannot grant permissions the actor does not possess.
      2. Cannot grant ALL service scope if the actor is restricted to SELECTED services.
      3. Cannot grant access to services outside the actor's allowed service scope.
    SUPER_ADMIN always passes.
    """
    if actor.role == UserRole.SUPER_ADMIN:
        return

    extra_perms = requested_permissions - actor.permission_codes
    if extra_perms:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Không thể cấp quyền bạn không sở hữu: {', '.join(sorted(extra_perms))}.",
        )

    actor_allowed = actor.allowed_service_ids
    if actor_allowed is not None:
        if requested_scope_mode == ServiceScopeMode.ALL:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn không thể cấp phạm vi 'Tất cả dịch vụ' vì tài khoản của bạn đang bị giới hạn phạm vi dịch vụ.",
            )
        if not requested_service_ids.issubset(actor_allowed):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn không thể cấp quyền truy cập cho dịch vụ nằm ngoài phạm vi quản lý của bạn.",
            )


def _validate_target_manageable(actor: User, target_user: User) -> None:
    """
    Prevent a restricted Sub-Admin from modifying, locking, or deleting another Sub-Admin
    who currently possesses permissions or service scopes outside the actor's own authority.
    SUPER_ADMIN always passes.
    """
    if actor.role == UserRole.SUPER_ADMIN:
        return

    higher_perms = target_user.permission_codes - actor.permission_codes
    if higher_perms:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bạn không thể thao tác trên nhân sự sở hữu quyền cao hơn quyền của bạn.",
        )

    actor_allowed = actor.allowed_service_ids
    if actor_allowed is not None:
        target_allowed = target_user.allowed_service_ids
        if target_allowed is None or not target_allowed.issubset(actor_allowed):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn không thể thao tác trên nhân sự có phạm vi dịch vụ rộng hơn phạm vi của bạn.",
            )


async def _validate_company_service_ids(
    company_id: uuid.UUID,
    service_ids: set[uuid.UUID],
    db: AsyncSession,
) -> None:
    """Verify every service_id belongs to the caller's company (tenant boundary)."""
    if not service_ids:
        return
    res = await db.execute(
        select(Service.id).where(
            Service.company_id == company_id,
            Service.id.in_(service_ids),
        )
    )
    found_ids = set(res.scalars().all())
    missing = service_ids - found_ids
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Một hoặc nhiều dịch vụ được chọn không tồn tại trong tổ chức của bạn.",
        )


async def _load_user_with_access(
    user_id: uuid.UUID,
    company_id: uuid.UUID,
    db: AsyncSession,
) -> User | None:
    stmt = (
        select(User)
        .options(
            selectinload(User.user_permissions),
            selectinload(User.service_scopes),
        )
        .where(
            User.id == user_id,
            User.company_id == company_id,
        )
    )
    return (await db.execute(stmt)).scalar_one_or_none()


@router.get(
    "/permissions-catalog",
    response_model=list[PermissionDefinitionResponse],
    summary="List all available granular permissions grouped by module",
)
async def get_permissions_catalog(
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    """Return the full catalog of granular permissions for rendering the Permission Matrix."""
    return PERMISSION_CATALOG


@router.get(
    "/",
    response_model=list[UserResponse],
    summary="List all users in the current company",
)
async def list_company_users(
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.USER_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Fetch all users belonging to the caller's company along with their permissions and service scopes.
    Strict tenant isolation enforced via `company_id`.
    """
    query = (
        select(User)
        .options(
            selectinload(User.user_permissions),
            selectinload(User.service_scopes),
        )
        .where(User.company_id == current_user.company_id)
        .order_by(User.created_at.desc())
    )
    result = await db.execute(query)
    users = result.scalars().all()
    return [UserResponse.from_user(u) for u in users]


@router.post(
    "/",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a Sub-Admin and directly grant permissions & service scope",
)
async def create_sub_admin(
    payload: SubAdminCreate,
    current_admin: Annotated[User, Depends(require_permissions(PermissionCode.USER_CREATE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Create a new Sub-Admin user within the caller's company and directly assign
    granular permissions and service scope in a single atomic transaction.
    """
    normalized_email = str(payload.email).strip().lower()
    # 1. Check if email already exists globally (case-insensitive)
    email_check = await db.execute(
        select(User).where(func.lower(User.email) == normalized_email)
    )
    if email_check.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email này đã được đăng ký trong hệ thống.",
        )

    perm_codes = {p.value for p in payload.permissions}
    service_ids = set(payload.service_ids) if payload.service_scope_mode == ServiceScopeMode.SELECTED else set()

    # 2. Validate anti-escalation & tenant service ownership
    _validate_grant_anti_escalation(
        actor=current_admin,
        requested_permissions=perm_codes,
        requested_scope_mode=payload.service_scope_mode,
        requested_service_ids=service_ids,
    )
    await _validate_company_service_ids(current_admin.company_id, service_ids, db)

    # 3. Create Sub-Admin user
    new_user = User(
        company_id=current_admin.company_id,
        full_name=(payload.full_name or "").strip() or None,
        email=normalized_email,
        hashed_password=hash_password(payload.password),
        role=UserRole.SUB_ADMIN,
        is_active=True,
        service_scope_mode=payload.service_scope_mode.value,
        token_version=1,
    )
    db.add(new_user)
    await db.flush()

    # 4. Insert direct permissions
    for code in sorted(perm_codes):
        db.add(UserPermission(user_id=new_user.id, permission_code=code))

    # 5. Insert selected service scopes
    for sid in sorted(service_ids):
        db.add(UserServiceScope(user_id=new_user.id, service_id=sid))

    await db.flush()
    loaded = await _load_user_with_access(new_user.id, current_admin.company_id, db)
    return UserResponse.from_user(loaded)


@router.patch(
    "/{user_id}",
    response_model=UserResponse,
    summary="Update a Sub-Admin's profile, permissions, service scope, or password",
)
async def update_sub_admin(
    user_id: uuid.UUID,
    payload: SubAdminUpdate,
    current_admin: Annotated[User, Depends(require_permissions(PermissionCode.USER_UPDATE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Update a Sub-Admin's details, granted permissions, service scope, active status, or password.
    Protects self-modification and SUPER_ADMIN accounts.
    """
    if user_id == current_admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Bạn không thể tự thay đổi quyền hoặc trạng thái của chính mình.",
        )

    target_user = await _load_user_with_access(user_id, current_admin.company_id, db)
    if not target_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Không tìm thấy nhân sự trong tổ chức của bạn.",
        )

    if target_user.role == UserRole.SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Không thể chỉnh sửa quyền hạn của tài khoản SUPER_ADMIN.",
        )

    _validate_target_manageable(current_admin, target_user)

    next_perms = (
        {p.value for p in payload.permissions}
        if payload.permissions is not None
        else target_user.permission_codes
    )
    next_scope_mode = (
        payload.service_scope_mode
        if payload.service_scope_mode is not None
        else ServiceScopeMode(target_user.service_scope_mode)
    )
    if next_scope_mode == ServiceScopeMode.ALL:
        next_service_ids: set[uuid.UUID] = set()
    elif payload.service_ids is not None:
        next_service_ids = set(payload.service_ids)
    else:
        next_service_ids = {s.service_id for s in (target_user.service_scopes or [])}

    # Anti-escalation & tenant validation
    _validate_grant_anti_escalation(
        actor=current_admin,
        requested_permissions=next_perms,
        requested_scope_mode=next_scope_mode,
        requested_service_ids=next_service_ids,
    )
    if payload.service_ids is not None or payload.service_scope_mode is not None:
        await _validate_company_service_ids(current_admin.company_id, next_service_ids, db)

    # Apply scalar field updates
    if payload.full_name is not None:
        target_user.full_name = payload.full_name.strip() or None

    if payload.is_active is not None:
        if target_user.is_active and not payload.is_active:
            target_user.token_version += 1
        target_user.is_active = payload.is_active

    if payload.password is not None:
        target_user.hashed_password = hash_password(payload.password)
        target_user.token_version += 1

    # Sync permissions if provided
    if payload.permissions is not None:
        await db.execute(
            delete(UserPermission)
            .where(UserPermission.user_id == user_id)
            .execution_options(synchronize_session=False)
        )
        db.expire(target_user, ["user_permissions"])
        for code in sorted(next_perms):
            db.add(UserPermission(user_id=user_id, permission_code=code))

    # Sync service scopes if mode or service_ids changed
    if payload.service_scope_mode is not None or payload.service_ids is not None:
        target_user.service_scope_mode = next_scope_mode.value
        await db.execute(
            delete(UserServiceScope)
            .where(UserServiceScope.user_id == user_id)
            .execution_options(synchronize_session=False)
        )
        db.expire(target_user, ["service_scopes"])
        if next_scope_mode == ServiceScopeMode.SELECTED:
            for sid in sorted(next_service_ids):
                db.add(UserServiceScope(user_id=user_id, service_id=sid))

    await db.flush()
    db.expire(target_user)
    reloaded = await _load_user_with_access(user_id, current_admin.company_id, db)
    return UserResponse.from_user(reloaded)


@router.patch(
    "/{user_id}/status",
    response_model=UserResponse,
    summary="Activate or deactivate a Sub-Admin",
)
async def update_user_status(
    user_id: uuid.UUID,
    payload: UserStatusUpdate,
    current_admin: Annotated[User, Depends(require_permissions(PermissionCode.USER_UPDATE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Update active status of a Sub-Admin in the company:
      - Prevents self-deactivation and modifying SUPER_ADMIN
      - Bumps token_version on deactivation for immediate JWT revocation
    """
    if user_id == current_admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Bạn không thể tự khóa tài khoản của chính mình.",
        )

    target_user = await _load_user_with_access(user_id, current_admin.company_id, db)
    if not target_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Không tìm thấy nhân sự trong tổ chức của bạn.",
        )

    if target_user.role == UserRole.SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Không thể khóa tài khoản SUPER_ADMIN.",
        )

    _validate_target_manageable(current_admin, target_user)

    if target_user.is_active and not payload.is_active:
        target_user.token_version += 1

    target_user.is_active = payload.is_active
    await db.flush()
    db.expire(target_user)
    reloaded = await _load_user_with_access(user_id, current_admin.company_id, db)

    return UserResponse.from_user(reloaded)


@router.delete(
    "/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a Sub-Admin account",
)
async def delete_sub_admin(
    user_id: uuid.UUID,
    current_admin: Annotated[User, Depends(require_permissions(PermissionCode.USER_DELETE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Permanently delete a Sub-Admin within the caller's company. Protects self and SUPER_ADMIN."""
    if user_id == current_admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Bạn không thể tự xóa tài khoản của chính mình.",
        )

    target_user = await _load_user_with_access(user_id, current_admin.company_id, db)
    if not target_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Không tìm thấy nhân sự trong tổ chức của bạn.",
        )

    if target_user.role == UserRole.SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Không thể xóa tài khoản SUPER_ADMIN.",
        )

    _validate_target_manageable(current_admin, target_user)

    await db.delete(target_user)
    await db.flush()
    return None
