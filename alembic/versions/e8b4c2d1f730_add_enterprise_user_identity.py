"""add enterprise user identity columns to services and conversation_sessions

Revision ID: e8b4c2d1f730
Revises: d7a3b9c4e612
Create Date: 2026-12-23 15:56:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e8b4c2d1f730"
down_revision: Union[str, Sequence[str], None] = "d7a3b9c4e612"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "services",
        sa.Column(
            "encrypted_identity_secret",
            sa.Text(),
            nullable=True,
            comment="Fernet-encrypted HS256/HMAC secret for enterprise end-user identity verification",
        ),
    )
    op.add_column(
        "services",
        sa.Column(
            "require_verified_identity",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment="When True, public widget endpoints require a valid X-Syragent-Identity JWT",
        ),
    )

    op.add_column(
        "conversation_sessions",
        sa.Column("external_user_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "conversation_sessions",
        sa.Column("external_user_name", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "conversation_sessions",
        sa.Column("external_user_email", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "conversation_sessions",
        sa.Column("external_user_role", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_conversation_sessions_external_user_id",
        "conversation_sessions",
        ["external_user_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_conversation_sessions_external_user_id", table_name="conversation_sessions")
    op.drop_column("conversation_sessions", "external_user_role")
    op.drop_column("conversation_sessions", "external_user_email")
    op.drop_column("conversation_sessions", "external_user_name")
    op.drop_column("conversation_sessions", "external_user_id")
    op.drop_column("services", "require_verified_identity")
    op.drop_column("services", "encrypted_identity_secret")
