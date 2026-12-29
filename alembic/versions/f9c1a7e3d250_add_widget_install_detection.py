"""add widget install detection columns to services

Revision ID: f9c1a7e3d250
Revises: e8b4c2d1f730
Create Date: 2026-12-29 16:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f9c1a7e3d250"
down_revision: Union[str, Sequence[str], None] = "e8b4c2d1f730"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "services",
        sa.Column(
            "widget_last_seen_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Last time widget.js loaded config from a whitelisted origin",
        ),
    )
    op.add_column(
        "services",
        sa.Column(
            "widget_last_seen_origin",
            sa.String(length=255),
            nullable=True,
            comment="Origin (scheme://host[:port]) of the last widget load",
        ),
    )


def downgrade() -> None:
    op.drop_column("services", "widget_last_seen_origin")
    op.drop_column("services", "widget_last_seen_at")
