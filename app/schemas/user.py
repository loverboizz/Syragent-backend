"""
Pydantic Schemas for User, Authentication, and Direct Per-User Permissions.

Handles:
  - User registration (creates Company + SUPER_ADMIN)
  - User login (returns JWT token + UserResponse)
  - Sub-Admin creation & update with direct permission grants and service scoping
  - User profile & status updates
"""

import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, Field

from app.core.permissions import PermissionCode, ServiceScopeMode
from app.models.user import User, UserRole


# ---------------------------------------------------------------------------
# Permission Catalog Response
# ---------------------------------------------------------------------------
class PermissionDefinitionResponse(BaseModel):
    """Metadata describing a single granular permission for the Dashboard Matrix."""

    code: str
    module: str
    module_label: str
    label: str
    description: str


# ---------------------------------------------------------------------------
# Auth Request Schemas
# ---------------------------------------------------------------------------
class UserRegisterRequest(BaseModel):
    """Payload for registering a new Company along with its initial Super Admin."""

    company_name: str = Field(
        ...,
        min_length=2,
        max_length=255,
        description="Company / Organization display name",
        examples=["Acme Corporation"],
    )
    full_name: str | None = Field(
        default=None,
        max_length=255,
        description="Super Admin full name",
        examples=["Nguyễn Văn An"],
    )
    email: EmailStr = Field(
        ...,
        description="Super Admin email address",
        examples=["admin@acme.com"],
    )
    password: str = Field(
        ...,
        min_length=8,
        max_length=128,
        description="Strong password (minimum 8 characters)",
        examples=["SecurePass#2026"],
    )


class UserLoginRequest(BaseModel):
    """Payload for authenticating an existing user."""

    email: EmailStr = Field(..., examples=["admin@acme.com"])
    password: str = Field(..., examples=["SecurePass#2026"])


# ---------------------------------------------------------------------------
# User Response Schemas
# ---------------------------------------------------------------------------
class UserResponse(BaseModel):
    """User profile response including effective permissions and service scope. Password hash is never exposed."""

    id: uuid.UUID
    company_id: uuid.UUID
    email: EmailStr
    full_name: str | None = None
    role: UserRole
    permissions: list[str] = Field(default_factory=list)
    service_scope_mode: str = ServiceScopeMode.ALL.value
    allowed_service_ids: list[uuid.UUID] = Field(default_factory=list)
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}

    @classmethod
    def from_user(cls, user: User) -> "UserResponse":
        """Build a UserResponse cleanly from an ORM User instance."""
        allowed = user.allowed_service_ids
        return cls(
            id=user.id,
            company_id=user.company_id,
            email=user.email,
            full_name=user.full_name,
            role=user.role,
            permissions=sorted(user.permission_codes),
            service_scope_mode=user.service_scope_mode,
            allowed_service_ids=sorted(allowed) if allowed is not None else [],
            is_active=user.is_active,
            created_at=user.created_at,
        )


class TokenResponse(BaseModel):
    """JWT Access Token + authenticated user profile returned after registration or login."""

    access_token: str
    token_type: str = "bearer"
    user: UserResponse


# ---------------------------------------------------------------------------
# User Management Schemas (Super Admin managing Sub-Admins & Permissions)
# ---------------------------------------------------------------------------
class SubAdminCreate(BaseModel):
    """Payload to create a new Sub-Admin and directly grant permissions + service scope."""

    full_name: str | None = Field(default=None, max_length=255, examples=["Nguyễn Văn An"])
    email: EmailStr = Field(..., examples=["staff@acme.com"])
    password: str = Field(
        ...,
        min_length=8,
        max_length=128,
        examples=["StaffPass#2026"],
    )
    permissions: list[PermissionCode] = Field(
        default_factory=list,
        description="Granular permissions granted directly to this Sub-Admin",
    )
    service_scope_mode: ServiceScopeMode = Field(
        default=ServiceScopeMode.ALL,
        description="ALL (all company services) or SELECTED (only service_ids)",
    )
    service_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description="Assigned Service IDs when service_scope_mode == SELECTED",
    )


class SubAdminUpdate(BaseModel):
    """Partial update schema for modifying a Sub-Admin's profile, permissions, service scope, or password."""

    full_name: str | None = Field(default=None, max_length=255)
    permissions: list[PermissionCode] | None = Field(
        default=None,
        description="Replaces the Sub-Admin's granted permissions when provided",
    )
    service_scope_mode: ServiceScopeMode | None = Field(default=None)
    service_ids: list[uuid.UUID] | None = Field(default=None)
    is_active: bool | None = Field(default=None)
    password: str | None = Field(default=None, min_length=8, max_length=128)


class UserStatusUpdate(BaseModel):
    """Payload to activate or revoke (deactivate) a Sub-Admin."""

    is_active: bool = Field(
        ...,
        description="Set False to revoke access, True to re-enable",
    )
