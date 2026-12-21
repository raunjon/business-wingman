"""Lead signals: what the drafter noticed about each lead, with the lead's own words.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lead_signals",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(length=32), nullable=False),
        sa.Column("strength", sa.String(length=8), nullable=False),
        sa.Column("objection", sa.String(length=16), nullable=True),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("message_id", sa.Integer(), nullable=False),
        sa.Column("draft_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["draft_id"], ["drafts.id"], name=op.f("fk_lead_signals_draft_id_drafts")
        ),
        sa.ForeignKeyConstraint(
            ["lead_id"], ["leads.id"], name=op.f("fk_lead_signals_lead_id_leads")
        ),
        sa.ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name=op.f("fk_lead_signals_message_id_messages")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lead_signals")),
    )
    op.create_index(op.f("ix_lead_signals_lead_id"), "lead_signals", ["lead_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_lead_signals_lead_id"), table_name="lead_signals")
    op.drop_table("lead_signals")
