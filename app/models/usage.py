"""
Usage Metering & Quota Management ORM Models.

Tracks:
  - UsageLog: Per-request token consumption, estimated USD cost, latency, and status
              for every LLM inference (Chat, ReAct, Playground) and RAG Embedding call.
  - CompanyQuota: 1-to-1 monthly token/request limits, warning threshold, and enforcement mode
                  (WARN_ONLY vs HARD_BLOCK) per enterprise tenant.
"""

import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class UsageOperationType(str, enum.Enum):
    CHAT_STREAM = "CHAT_STREAM"
    CHAT_SYNC = "CHAT_SYNC"
    REACT_LOOP = "REACT_LOOP"
    PLAYGROUND = "PLAYGROUND"
    EMBEDDING = "EMBEDDING"


class QuotaEnforcementMode(str, enum.Enum):
    WARN_ONLY = "WARN_ONLY"
    HARD_BLOCK = "HARD_BLOCK"


class UsageLog(Base):
    __tablename__ = "usage_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    service_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("services.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )

    operation_type: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default=UsageOperationType.CHAT_STREAM.value,
        index=True,
    )
    llm_provider: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="google",
    )
    model_name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        index=True,
    )

    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    estimated_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 6),
        nullable=False,
        default=Decimal("0.000000"),
    )
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    is_estimated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="success")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        index=True,
    )

    __table_args__ = (
        Index("ix_usage_logs_company_created", "company_id", "created_at"),
        Index("ix_usage_logs_service_created", "service_id", "created_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<UsageLog(id={self.id}, model='{self.model_name}', "
            f"tokens={self.total_tokens}, cost=${self.estimated_cost_usd})>"
        )


class CompanyQuota(Base):
    __tablename__ = "company_quotas"

    company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        primary_key=True,
    )
    plan_name: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="STARTER",
        server_default="STARTER",
    )
    monthly_token_limit: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=1_000_000,
        server_default="1000000",
    )
    monthly_request_limit: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=5_000,
        server_default="5000",
    )
    warning_threshold_pct: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=80,
        server_default="80",
    )
    enforcement_mode: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=QuotaEnforcementMode.WARN_ONLY.value,
        server_default=QuotaEnforcementMode.WARN_ONLY.value,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    def __repr__(self) -> str:
        return (
            f"<CompanyQuota(company_id={self.company_id}, plan='{self.plan_name}', "
            f"token_limit={self.monthly_token_limit}, mode='{self.enforcement_mode}')>"
        )
