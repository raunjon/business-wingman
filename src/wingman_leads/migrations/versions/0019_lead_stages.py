"""Where each lead is on the conversion path, and each move (BW-78).

Every lead starts due, so the worker places leads that were there before.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("leads") as batch:
        batch.add_column(sa.Column("stage", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("stage_entered_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("stage_reason", sa.Text(), nullable=True))
        batch.add_column(sa.Column("stage_due", sa.Boolean(), nullable=True))
        batch.create_index(batch.f("ix_leads_stage_due"), ["stage_due"])
    op.execute(sa.text("UPDATE leads SET stage_due = :due").bindparams(due=True))
    op.create_table(
        "lead_stages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(length=64), nullable=False),
        sa.Column("previous_stage", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("entered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["lead_id"], ["leads.id"], name=op.f("fk_lead_stages_lead_id_leads")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lead_stages")),
    )
    op.create_index(op.f("ix_lead_stages_lead_id"), "lead_stages", ["lead_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_lead_stages_lead_id"), table_name="lead_stages")
    op.drop_table("lead_stages")
    with op.batch_alter_table("leads") as batch:
        batch.drop_index(batch.f("ix_leads_stage_due"))
        batch.drop_column("stage_due")
        batch.drop_column("stage_reason")
        batch.drop_column("stage_entered_at")
        batch.drop_column("stage")
