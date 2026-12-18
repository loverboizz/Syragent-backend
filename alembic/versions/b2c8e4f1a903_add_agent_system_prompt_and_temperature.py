"""add system_prompt and temperature columns to agents

Revision ID: b2c8e4f1a903
Revises: a7b4c9d2e518
Create Date: 2026-12-18 15:46:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b2c8e4f1a903"
down_revision: Union[str, Sequence[str], None] = "a7b4c9d2e518"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "system_prompt",
            sa.Text(),
            nullable=True,
            comment="Custom persona / system instructions configured per Service Agent",
        ),
    )
    op.add_column(
        "agents",
        sa.Column(
            "temperature",
            sa.Float(),
            nullable=False,
            server_default="0.3",
            comment="Sampling temperature (0.0 - 1.0) controlling response creativity",
        ),
    )


def downgrade() -> None:
    op.drop_column("agents", "temperature")
    op.drop_column("agents", "system_prompt")
