"""Relay and events settings set over the API (BW-129): one row, empty until your system sends
them; nothing to backfill, since `.env` keeps applying while there is none.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "integration_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("relay_send_url", sa.Text(), nullable=True),
        sa.Column("relay_secret", sa.Text(), nullable=True),
        sa.Column("events_url", sa.Text(), nullable=True),
        sa.Column("events_secret", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(length=60), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_integration_settings")),
    )


def downgrade() -> None:
    op.drop_table("integration_settings")
