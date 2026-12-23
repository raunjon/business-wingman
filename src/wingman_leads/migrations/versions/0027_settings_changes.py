"""Settings changes (BW-90): each change to a mode, the drafting choice or the reply wait, with
who made it. A new table only; nothing to backfill (earlier changes weren't kept).

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "settings_changes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("setting", sa.String(20), nullable=False),
        sa.Column("target", sa.String(64), nullable=True),
        sa.Column("before", sa.JSON(), nullable=False),
        sa.Column("after", sa.JSON(), nullable=False),
        sa.Column("by", sa.String(60), nullable=False),
        sa.Column("api_key_id", sa.Integer(), nullable=True),
        sa.Column("forced", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_settings_changes_api_key_id", "settings_changes", ["api_key_id"])


def downgrade() -> None:
    op.drop_index("ix_settings_changes_api_key_id", table_name="settings_changes")
    op.drop_table("settings_changes")
