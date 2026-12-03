"""
Per-User Permission & Service Scope ORM Models.

Provides:
  - UserPermission: granular `<module>:<action>` permissions granted directly to a Sub-Admin.
  - UserServiceScope: explicit service-level access restrictions when `service_scope_mode == 'SELECTED'`.
"""

import uuid
from datetime import datetime

from sqlalchemy import String, DateTime, ForeignKey, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class UserPermission(Base):
    __tablename__ = "user_permissions"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    permission_code: Mapped[str] = mapped_column(
        String(64),
        primary_key=True,
        comment="Granular permission code (e.g. 'knowledge:write', 'conversation:read')",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    user: Mapped["User"] = relationship(
        "User",
        back_populates="user_permissions",
    )

    def __repr__(self) -> str:
        return f"<UserPermission(user_id={self.user_id}, code='{self.permission_code}')>"


class UserServiceScope(Base):
    __tablename__ = "user_service_scopes"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    service_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("services.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    user: Mapped["User"] = relationship(
        "User",
        back_populates="service_scopes",
    )
    service: Mapped["Service"] = relationship(
        "Service",
        back_populates="user_scopes",
    )

    def __repr__(self) -> str:
        return f"<UserServiceScope(user_id={self.user_id}, service_id={self.service_id})>"
