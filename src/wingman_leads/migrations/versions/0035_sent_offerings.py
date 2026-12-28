"""Offerings sent by the business's own system (BW-130): one row while they replace the knowledge
folder's. A new table; nothing to backfill (with no row the folder's offerings apply, as before).

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "sent_offerings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sent_offerings")),
    )


def downgrade() -> None:
    op.drop_table("sent_offerings")
