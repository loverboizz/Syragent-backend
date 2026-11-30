"""
User Model.

Represents platform users (SUPER_ADMIN or SUB_ADMIN).
Scoped to a Company via company_id FK for multi-tenancy.
"""

import enum
import uuid
from datetime import datetime

from sqlalchemy import String, Boolean, Integer, DateTime, Enum, ForeignKey, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.core.permissions import ALL_PERMISSION_CODES, ServiceScopeMode


class UserRole(str, enum.Enum):
    """Access control roles."""
    SUPER_ADMIN = "SUPER_ADMIN"
    SUB_ADMIN = "SUB_ADMIN"


class User(Base):
    __tablename__ = "users"

    # --- Primary Key (UUID) ---
    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    # --- Tenant FK ---
    company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="Tenant isolation key",
    )

    # --- Fields ---
    full_name: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        comment="User display name",
    )
    email: Mapped[str] = mapped_column(
        String(320),  # RFC 5321 max email length
        nullable=False,
        unique=True,
        index=True,
    )
    hashed_password: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role", create_constraint=True),
        nullable=False,
        default=UserRole.SUB_ADMIN,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        comment="Super admin can deactivate sub-admins",
    )
    service_scope_mode: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=ServiceScopeMode.ALL.value,
        server_default=ServiceScopeMode.ALL.value,
        comment="ALL (all company services) or SELECTED (restricted via user_service_scopes)",
    )
    token_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default="1",
        comment="Incremented on deactivation or password reset to immediately revoke active JWTs",
    )

    # --- Timestamps ---
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    # --- Relationships ---
    company: Mapped["Company"] = relationship(
        "Company",
        back_populates="users",
    )
    user_permissions: Mapped[list["UserPermission"]] = relationship(
        "UserPermission",
        back_populates="user",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    service_scopes: Mapped[list["UserServiceScope"]] = relationship(
        "UserServiceScope",
        back_populates="user",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    @property
    def is_super_admin(self) -> bool:
        return self.role == UserRole.SUPER_ADMIN

    @property
    def permission_codes(self) -> set[str]:
        """Effective granular permissions for this user."""
        if self.role == UserRole.SUPER_ADMIN:
            return set(ALL_PERMISSION_CODES)
        return {p.permission_code for p in (self.user_permissions or [])}

    @property
    def allowed_service_ids(self) -> set[uuid.UUID] | None:
        """
        Returns None if the user can access ALL services in their company,
        or a set of allowed Service UUIDs when service_scope_mode == 'SELECTED'.
        """
        if self.role == UserRole.SUPER_ADMIN or self.service_scope_mode == ServiceScopeMode.ALL.value:
            return None
        return {s.service_id for s in (self.service_scopes or [])}

    def __repr__(self) -> str:
        return f"<User(id={self.id}, email='{self.email}', role={self.role})>"

