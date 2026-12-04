"""
Unit Tests for Syragent Per-User Granular Permissions & Service-Level Scoping.

Verifies:
  1. Permission Registry integrity (26 codes, catalog completeness, no duplicates)
  2. User effective permissions & service scope properties (SUPER_ADMIN vs SUB_ADMIN)
  3. require_permissions dependency (allow/deny, require_all=True/False, SUPER_ADMIN bypass)
  4. user_can_access_service & anti-privilege-escalation validation
  5. JWT token_version (`tv`) embedding and decoding
  6. Schema validation (SubAdminCreate, SubAdminUpdate, UserResponse.from_user)
"""

import asyncio
import os
import sys
import uuid
from datetime import datetime, timezone

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Provide dummy env vars when running standalone unit tests without a local .env file
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")

sys.path.insert(0, os.path.abspath("."))

from fastapi import HTTPException

from app.core.permissions import (
    ALL_PERMISSION_CODES,
    PERMISSION_CATALOG,
    PermissionCode,
    ServiceScopeMode,
)
from app.core.security import create_access_token, decode_access_token
from app.core.deps import require_permissions, user_can_access_service
from app.api.v1.users import _validate_grant_anti_escalation, _validate_target_manageable
from app.models.user import User, UserRole
from app.models.user_permission import UserPermission, UserServiceScope
from app.schemas.user import SubAdminCreate, UserResponse


def _make_user(
    role: UserRole = UserRole.SUB_ADMIN,
    perms: list[str] | None = None,
    scope_mode: str = ServiceScopeMode.ALL.value,
    service_ids: list[uuid.UUID] | None = None,
) -> User:
    uid = uuid.uuid4()
    u = User(
        id=uid,
        company_id=uuid.uuid4(),
        full_name="Test User",
        email=f"user_{uid.hex[:6]}@acme.vn",
        hashed_password="hashed",
        role=role,
        is_active=True,
        service_scope_mode=scope_mode,
        token_version=1,
        created_at=datetime.now(timezone.utc),
    )
    u.user_permissions = [
        UserPermission(user_id=uid, permission_code=code) for code in (perms or [])
    ]
    u.service_scopes = [
        UserServiceScope(user_id=uid, service_id=sid) for sid in (service_ids or [])
    ]
    return u


def test_permission_catalog_integrity():
    catalog_codes = [item["code"] for item in PERMISSION_CATALOG]
    assert len(catalog_codes) == len(set(catalog_codes)), "Duplicate permission codes in catalog"
    assert set(catalog_codes) == ALL_PERMISSION_CODES, "Catalog codes must match PermissionCode enum"
    assert len(ALL_PERMISSION_CODES) == 26
    print("[PASS] Permission catalog integrity (26 unique codes)")


def test_user_effective_permissions_and_scopes():
    svc_a, svc_b = uuid.uuid4(), uuid.uuid4()

    super_admin = _make_user(role=UserRole.SUPER_ADMIN, perms=[], scope_mode="SELECTED", service_ids=[])
    assert super_admin.permission_codes == set(ALL_PERMISSION_CODES)
    assert super_admin.allowed_service_ids is None
    assert user_can_access_service(super_admin, svc_a) is True
    assert user_can_access_service(super_admin, svc_b) is True

    sub_empty = _make_user(role=UserRole.SUB_ADMIN, perms=[], scope_mode="ALL")
    assert sub_empty.permission_codes == set()
    assert sub_empty.allowed_service_ids is None

    sub_scoped = _make_user(
        role=UserRole.SUB_ADMIN,
        perms=[PermissionCode.CONVERSATION_READ.value, PermissionCode.KNOWLEDGE_WRITE.value],
        scope_mode="SELECTED",
        service_ids=[svc_a],
    )
    assert sub_scoped.permission_codes == {"conversation:read", "knowledge:write"}
    assert sub_scoped.allowed_service_ids == {svc_a}
    assert user_can_access_service(sub_scoped, svc_a) is True
    assert user_can_access_service(sub_scoped, svc_b) is False
    print("[PASS] User effective permissions and service scopes")


async def test_require_permissions_dependency():
    super_admin = _make_user(role=UserRole.SUPER_ADMIN)
    sub_cskh = _make_user(
        role=UserRole.SUB_ADMIN,
        perms=[PermissionCode.CONVERSATION_READ.value, PermissionCode.CONVERSATION_UPDATE.value],
    )

    check_conv_read = require_permissions(PermissionCode.CONVERSATION_READ)
    check_conv_delete = require_permissions(PermissionCode.CONVERSATION_DELETE)
    check_any_widget = require_permissions(
        PermissionCode.WIDGET_READ,
        PermissionCode.WIDGET_UPDATE,
        require_all=False,
    )

    # SUPER_ADMIN bypasses all
    assert await check_conv_delete(super_admin) is super_admin

    # SUB_ADMIN allowed for granted permission
    assert await check_conv_read(sub_cskh) is sub_cskh

    # SUB_ADMIN blocked for missing permission
    try:
        await check_conv_delete(sub_cskh)
        raise AssertionError("Expected 403 for missing conversation:delete")
    except HTTPException as exc:
        assert exc.status_code == 403

    try:
        await check_any_widget(sub_cskh)
        raise AssertionError("Expected 403 for missing any widget permission")
    except HTTPException as exc:
        assert exc.status_code == 403

    print("[PASS] require_permissions dependency enforcement")


def test_anti_privilege_escalation():
    svc_a, svc_b = uuid.uuid4(), uuid.uuid4()
    super_admin = _make_user(role=UserRole.SUPER_ADMIN)

    # SUPER_ADMIN can grant anything
    _validate_grant_anti_escalation(
        actor=super_admin,
        requested_permissions={PermissionCode.TOOL_MANAGE.value},
        requested_scope_mode=ServiceScopeMode.ALL,
        requested_service_ids=set(),
    )

    # Restricted SUB_ADMIN with user:create + conversation:read on svc_a only
    sub_mgr = _make_user(
        role=UserRole.SUB_ADMIN,
        perms=[PermissionCode.USER_CREATE.value, PermissionCode.CONVERSATION_READ.value],
        scope_mode=ServiceScopeMode.SELECTED.value,
        service_ids=[svc_a],
    )

    # Valid subset grant
    _validate_grant_anti_escalation(
        actor=sub_mgr,
        requested_permissions={PermissionCode.CONVERSATION_READ.value},
        requested_scope_mode=ServiceScopeMode.SELECTED,
        requested_service_ids={svc_a},
    )

    # Escalating permission must fail with 403
    try:
        _validate_grant_anti_escalation(
            actor=sub_mgr,
            requested_permissions={PermissionCode.TOOL_MANAGE.value},
            requested_scope_mode=ServiceScopeMode.SELECTED,
            requested_service_ids={svc_a},
        )
        raise AssertionError("Expected 403 for permission escalation")
    except HTTPException as exc:
        assert exc.status_code == 403

    # Escalating scope SELECTED -> ALL must fail with 403
    try:
        _validate_grant_anti_escalation(
            actor=sub_mgr,
            requested_permissions={PermissionCode.CONVERSATION_READ.value},
            requested_scope_mode=ServiceScopeMode.ALL,
            requested_service_ids=set(),
        )
        raise AssertionError("Expected 403 for scope mode escalation")
    except HTTPException as exc:
        assert exc.status_code == 403

    # Assigning out-of-scope service svc_b must fail with 403
    try:
        _validate_grant_anti_escalation(
            actor=sub_mgr,
            requested_permissions={PermissionCode.CONVERSATION_READ.value},
            requested_scope_mode=ServiceScopeMode.SELECTED,
            requested_service_ids={svc_b},
        )
        raise AssertionError("Expected 403 for out-of-scope service grant")
    except HTTPException as exc:
        assert exc.status_code == 403

    # Target Sub-Admin with higher permissions cannot be locked/deleted by lower Sub-Admin
    sub_higher = _make_user(
        role=UserRole.SUB_ADMIN,
        perms=[PermissionCode.CONVERSATION_READ.value, PermissionCode.TOOL_MANAGE.value],
        scope_mode=ServiceScopeMode.SELECTED.value,
        service_ids=[svc_a],
    )
    try:
        _validate_target_manageable(sub_mgr, sub_higher)
        raise AssertionError("Expected 403 when managing higher-privileged Sub-Admin")
    except HTTPException as exc:
        assert exc.status_code == 403

    # Target Sub-Admin with wider scope (ALL) cannot be locked/deleted by SELECTED Sub-Admin
    sub_wider = _make_user(
        role=UserRole.SUB_ADMIN,
        perms=[PermissionCode.CONVERSATION_READ.value],
        scope_mode=ServiceScopeMode.ALL.value,
    )
    try:
        _validate_target_manageable(sub_mgr, sub_wider)
        raise AssertionError("Expected 403 when managing wider-scope Sub-Admin")
    except HTTPException as exc:
        assert exc.status_code == 403

    # Valid target within actor's permissions & scope passes
    sub_peer = _make_user(
        role=UserRole.SUB_ADMIN,
        perms=[PermissionCode.CONVERSATION_READ.value],
        scope_mode=ServiceScopeMode.SELECTED.value,
        service_ids=[svc_a],
    )
    _validate_target_manageable(sub_mgr, sub_peer)
    _validate_target_manageable(super_admin, sub_higher)

    print("[PASS] Anti-privilege-escalation safeguards")


def test_jwt_token_version_and_schemas():
    uid = uuid.uuid4()
    token = create_access_token(subject=uid, token_version=3)
    payload = decode_access_token(token)
    assert payload is not None
    assert payload["sub"] == str(uid)
    assert payload["tv"] == 3

    svc_a = uuid.uuid4()
    create_payload = SubAdminCreate(
        full_name="Nguyễn Văn B",
        email="b@acme.vn",
        password="Password#123",
        permissions=[PermissionCode.KNOWLEDGE_WRITE, PermissionCode.CONVERSATION_READ],
        service_scope_mode=ServiceScopeMode.SELECTED,
        service_ids=[svc_a],
    )
    assert len(create_payload.permissions) == 2

    user_orm = _make_user(
        role=UserRole.SUB_ADMIN,
        perms=[PermissionCode.KNOWLEDGE_WRITE.value],
        scope_mode=ServiceScopeMode.SELECTED.value,
        service_ids=[svc_a],
    )
    resp = UserResponse.from_user(user_orm)
    assert resp.permissions == ["knowledge:write"]
    assert resp.allowed_service_ids == [svc_a]
    assert resp.full_name == "Test User"
    print("[PASS] JWT token_version and Pydantic schemas")


async def main():
    test_permission_catalog_integrity()
    test_user_effective_permissions_and_scopes()
    await test_require_permissions_dependency()
    test_anti_privilege_escalation()
    test_jwt_token_version_and_schemas()
    print("\n[ALL PERMISSION TESTS PASS]")


if __name__ == "__main__":
    asyncio.run(main())
