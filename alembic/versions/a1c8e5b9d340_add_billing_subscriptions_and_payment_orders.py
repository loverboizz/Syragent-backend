"""add billing subscriptions and payment orders tables

Revision ID: a1c8e5b9d340
Revises: f9c1a7e3d250
Create Date: 2027-01-01 19:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "a1c8e5b9d340"
down_revision: Union[str, Sequence[str], None] = "f9c1a7e3d250"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "company_subscriptions",
        sa.Column(
            "company_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("companies.id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "plan_code",
            sa.String(length=30),
            nullable=False,
            server_default="STARTER",
        ),
        sa.Column(
            "billing_cycle",
            sa.String(length=20),
            nullable=False,
            server_default="MONTHLY",
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="ACTIVE",
        ),
        sa.Column("current_period_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pending_plan_code", sa.String(length=30), nullable=True),
        sa.Column("pending_billing_cycle", sa.String(length=20), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )

    op.create_table(
        "payment_orders",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "company_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("companies.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("order_code", sa.BigInteger(), nullable=False),
        sa.Column(
            "order_type",
            sa.String(length=20),
            nullable=False,
            server_default="UPGRADE",
        ),
        sa.Column("plan_code", sa.String(length=30), nullable=False),
        sa.Column("billing_cycle", sa.String(length=20), nullable=False),
        sa.Column("amount_vnd", sa.Integer(), nullable=False),
        sa.Column(
            "currency",
            sa.String(length=10),
            nullable=False,
            server_default="VND",
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="PENDING",
        ),
        sa.Column(
            "provider",
            sa.String(length=20),
            nullable=False,
            server_default="PAYOS",
        ),
        sa.Column("provider_payment_link_id", sa.String(length=128), nullable=True),
        sa.Column("checkout_url", sa.Text(), nullable=True),
        sa.Column("qr_code", sa.Text(), nullable=True),
        sa.Column("provider_reference", sa.String(length=128), nullable=True),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("webhook_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("order_code", name="uq_payment_orders_order_code"),
    )

    op.create_index("ix_payment_orders_company_id", "payment_orders", ["company_id"])
    op.create_index("ix_payment_orders_order_code", "payment_orders", ["order_code"], unique=True)
    op.create_index("ix_payment_orders_status", "payment_orders", ["status"])
    op.create_index("ix_payment_orders_created_at", "payment_orders", ["created_at"])
    op.create_index(
        "ix_payment_orders_company_created",
        "payment_orders",
        ["company_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_payment_orders_company_created", table_name="payment_orders")
    op.drop_index("ix_payment_orders_created_at", table_name="payment_orders")
    op.drop_index("ix_payment_orders_status", table_name="payment_orders")
    op.drop_index("ix_payment_orders_order_code", table_name="payment_orders")
    op.drop_index("ix_payment_orders_company_id", table_name="payment_orders")
    op.drop_table("payment_orders")
    op.drop_table("company_subscriptions")
