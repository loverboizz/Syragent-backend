"""upgrade knowledge_chunks management columns and indexes

Revision ID: c4d9e1f8b205
Revises: b2c8e4f1a903
Create Date: 2026-12-18 19:50:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c4d9e1f8b205"
down_revision: Union[str, Sequence[str], None] = "b2c8e4f1a903"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "knowledge_chunks",
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
            comment="Whether this chunk is active for RAG retrieval",
        ),
    )
    op.add_column(
        "knowledge_chunks",
        sa.Column(
            "source_type",
            sa.String(length=32),
            nullable=False,
            server_default="file",
            comment="Origin type of the chunk: 'file', 'text', 'qa', or 'url'",
        ),
    )
    op.add_column(
        "knowledge_chunks",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_knowledge_chunks_is_active",
        "knowledge_chunks",
        ["is_active"],
        unique=False,
    )
    op.create_index(
        "ix_knowledge_chunks_agent_source",
        "knowledge_chunks",
        ["agent_id", "source"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_knowledge_chunks_agent_source", table_name="knowledge_chunks")
    op.drop_index("ix_knowledge_chunks_is_active", table_name="knowledge_chunks")
    op.drop_column("knowledge_chunks", "updated_at")
    op.drop_column("knowledge_chunks", "source_type")
    op.drop_column("knowledge_chunks", "is_active")
