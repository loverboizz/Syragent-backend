"""add feedback column to chat_messages

Revision ID: d7a3b9c4e612
Revises: c4d9e1f8b205
Create Date: 2026-12-20 20:22:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d7a3b9c4e612"
down_revision: Union[str, Sequence[str], None] = "c4d9e1f8b205"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "chat_messages",
        sa.Column(
            "feedback",
            sa.String(length=16),
            nullable=True,
            comment="Customer rating on assistant message: 'up' | 'down' | None",
        ),
    )


def downgrade() -> None:
    op.drop_column("chat_messages", "feedback")
