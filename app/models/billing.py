"""
Tier Subscription & PayOS Payment Order ORM Models.

Tracks:
  - CompanySubscription: 1-to-1 active subscription tier, billing cycle (MONTHLY/YEARLY),
    active period timestamps, and optional scheduled downgrade per Company.
  - PaymentOrder: Immutable transaction ledger of PayOS / Sandbox checkout orders,
    VietQR payloads, payment status transitions, and audited webhook payloads.
"""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.plans import BillingCycle, PlanCode


class SubscriptionStatus(str, enum.Enum):
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    CANCELED = "CANCELED"


class PaymentOrderStatus(str, enum.Enum):
    PENDING = "PENDING"
    PAID = "PAID"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"


class PaymentOrderType(str, enum.Enum):
    UPGRADE = "UPGRADE"
    RENEWAL = "RENEWAL"
    SWITCH_CYCLE = "SWITCH_CYCLE"


class CompanySubscription(Base):
    __tablename__ = "company_subscriptions"

    company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("companies.id", ondelete="CASCADE"),
        primary_key=True,
    )
    plan_code: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default=PlanCode.STARTER.value,
        server_default=PlanCode.STARTER.value,
    )
    billing_cycle: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=BillingCycle.MONTHLY.value,
        server_default=BillingCycle.MONTHLY.value,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=SubscriptionStatus.ACTIVE.value,
        server_default=SubscriptionStatus.ACTIVE.value,
    )
    current_period_start: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    current_period_end: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    pending_plan_code: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
        default=None,
    )
    pending_billing_cycle: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
        default=None,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    def __repr__(self) -> str:
        return (
            f"<CompanySubscription(company_id={self.company_id}, "
            f"plan='{self.plan_code}', cycle='{self.billing_cycle}', status='{self.status}')>"
        )


class PaymentOrder(Base):
    __tablename__ = "payment_orders"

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
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    order_code: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        unique=True,
        index=True,
        comment="Unique positive integer <= 9007199254740991 required by PayOS",
    )
    order_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=PaymentOrderType.UPGRADE.value,
        server_default=PaymentOrderType.UPGRADE.value,
    )
    plan_code: Mapped[str] = mapped_column(String(30), nullable=False)
    billing_cycle: Mapped[str] = mapped_column(String(20), nullable=False)
    amount_vnd: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default="VND",
        server_default="VND",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=PaymentOrderStatus.PENDING.value,
        server_default=PaymentOrderStatus.PENDING.value,
        index=True,
    )
    provider: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="PAYOS",
        server_default="PAYOS",
    )
    provider_payment_link_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    checkout_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    qr_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)

    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    webhook_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        index=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    __table_args__ = (
        Index("ix_payment_orders_company_created", "company_id", "created_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<PaymentOrder(order_code={self.order_code}, plan='{self.plan_code}', "
            f"amount={self.amount_vnd}, status='{self.status}')>"
        )
