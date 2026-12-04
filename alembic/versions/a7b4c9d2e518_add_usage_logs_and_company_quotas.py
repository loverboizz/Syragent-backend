"""add usage_logs, company_quotas tables and service monthly_token_limit

Revision ID: a7b4c9d2e518
Revises: f3a9d2e7b104
Create Date: 2026-12-04 20:25:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a7b4c9d2e518"
down_revision: Union[str, None] = "f3a9d2e7b104"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Optional per-service monthly token limit
    op.add_column(
        "services",
        sa.Column(
            "monthly_token_limit",
            sa.BigInteger(),
            nullable=True,
            comment="Optional per-service monthly token limit (NULL = inherit company quota)",
        ),
    )

    # 2. Create `company_quotas` table
    op.create_table(
        "company_quotas",
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("plan_name", sa.String(length=50), nullable=False, server_default="STARTER"),
        sa.Column("monthly_token_limit", sa.BigInteger(), nullable=False, server_default="1000000"),
        sa.Column("monthly_request_limit", sa.Integer(), nullable=False, server_default="5000"),
        sa.Column("warning_threshold_pct", sa.Integer(), nullable=False, server_default="80"),
        sa.Column("enforcement_mode", sa.String(length=20), nullable=False, server_default="WARN_ONLY"),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("company_id"),
    )

    # 3. Create `usage_logs` table
    op.create_table(
        "usage_logs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("company_id", sa.UUID(), nullable=False),
        sa.Column("service_id", sa.UUID(), nullable=True),
        sa.Column("agent_id", sa.UUID(), nullable=True),
        sa.Column("operation_type", sa.String(length=30), nullable=False, server_default="CHAT_STREAM"),
        sa.Column("llm_provider", sa.String(length=50), nullable=False, server_default="google"),
        sa.Column("model_name", sa.String(length=100), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("estimated_cost_usd", sa.Numeric(precision=12, scale=6), nullable=False, server_default="0"),
        sa.Column("latency_ms", sa.Float(), nullable=False, server_default="0"),
        sa.Column("is_estimated", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="success"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["service_id"], ["services.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["agent_id"], ["agents.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_usage_logs_company_id", "usage_logs", ["company_id"], unique=False)
    op.create_index("ix_usage_logs_service_id", "usage_logs", ["service_id"], unique=False)
    op.create_index("ix_usage_logs_operation_type", "usage_logs", ["operation_type"], unique=False)
    op.create_index("ix_usage_logs_model_name", "usage_logs", ["model_name"], unique=False)
    op.create_index("ix_usage_logs_created_at", "usage_logs", ["created_at"], unique=False)
    op.create_index("ix_usage_logs_company_created", "usage_logs", ["company_id", "created_at"], unique=False)
    op.create_index("ix_usage_logs_service_created", "usage_logs", ["service_id", "created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_usage_logs_service_created", table_name="usage_logs")
    op.drop_index("ix_usage_logs_company_created", table_name="usage_logs")
    op.drop_index("ix_usage_logs_created_at", table_name="usage_logs")
    op.drop_index("ix_usage_logs_model_name", table_name="usage_logs")
    op.drop_index("ix_usage_logs_operation_type", table_name="usage_logs")
    op.drop_index("ix_usage_logs_service_id", table_name="usage_logs")
    op.drop_index("ix_usage_logs_company_id", table_name="usage_logs")
    op.drop_table("usage_logs")
    op.drop_table("company_quotas")
    op.drop_column("services", "monthly_token_limit")
