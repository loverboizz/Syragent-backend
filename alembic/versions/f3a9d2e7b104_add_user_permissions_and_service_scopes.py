"""add user_permissions and user_service_scopes tables and user metadata columns

Revision ID: f3a9d2e7b104
Revises: c6518fee5344
Create Date: 2026-11-30 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f3a9d2e7b104"
down_revision: Union[str, None] = "c6518fee5344"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Add user metadata & authorization columns to `users`
    # Existing SUB_ADMIN accounts intentionally start with empty permissions ([])
    # so Super Admins explicitly grant permissions from scratch.
    op.add_column(
        "users",
        sa.Column(
            "full_name",
            sa.String(length=255),
            nullable=True,
            comment="User display name",
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "service_scope_mode",
            sa.String(length=20),
            nullable=False,
            server_default="ALL",
            comment="ALL (all company services) or SELECTED (restricted via user_service_scopes)",
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "token_version",
            sa.Integer(),
            nullable=False,
            server_default="1",
            comment="Incremented on deactivation or password reset to immediately revoke active JWTs",
        ),
    )

    # 2. Create `user_permissions` table (direct per-user permission grants)
    op.create_table(
        "user_permissions",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column(
            "permission_code",
            sa.String(length=64),
            nullable=False,
            comment="Granular permission code (e.g. 'knowledge:write', 'conversation:read')",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "permission_code"),
    )
    op.create_index(
        op.f("ix_user_permissions_user_id"),
        "user_permissions",
        ["user_id"],
        unique=False,
    )

    # 3. Create `user_service_scopes` table (per-user service access restrictions)
    op.create_table(
        "user_service_scopes",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("service_id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["service_id"], ["services.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "service_id"),
    )
    op.create_index(
        op.f("ix_user_service_scopes_user_id"),
        "user_service_scopes",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_user_service_scopes_service_id"),
        "user_service_scopes",
        ["service_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_user_service_scopes_service_id"), table_name="user_service_scopes")
    op.drop_index(op.f("ix_user_service_scopes_user_id"), table_name="user_service_scopes")
    op.drop_table("user_service_scopes")

    op.drop_index(op.f("ix_user_permissions_user_id"), table_name="user_permissions")
    op.drop_table("user_permissions")

    op.drop_column("users", "token_version")
    op.drop_column("users", "service_scope_mode")
    op.drop_column("users", "full_name")
