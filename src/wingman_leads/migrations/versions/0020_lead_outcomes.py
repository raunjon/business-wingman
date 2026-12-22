"""Outcomes of the steps a person does, the brief's notes and opening line, and leads closed
as lost (BW-80).

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OUTCOMES = ("converted", "maybe", "not_interested", "no_answer")
SOURCES = ("desk", "api")


def upgrade() -> None:
    with op.batch_alter_table("leads") as batch:
        batch.add_column(sa.Column("lost_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "lead_outcomes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column(
            "outcome",
            sa.Enum(*OUTCOMES, name="outcome", native_enum=False, create_constraint=True),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("stage", sa.String(length=64), nullable=True),
        sa.Column(
            "source",
            sa.Enum(*SOURCES, name="outcome_source", native_enum=False, create_constraint=True),
            nullable=False,
        ),
        sa.Column("external_id", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["lead_id"], ["leads.id"], name=op.f("fk_lead_outcomes_lead_id_leads")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lead_outcomes")),
        sa.UniqueConstraint("external_id", name=op.f("uq_lead_outcomes_external_id")),
    )
    op.create_index(op.f("ix_lead_outcomes_lead_id"), "lead_outcomes", ["lead_id"])
    op.create_table(
        "lead_briefs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("notes_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("opening_line", sa.Text(), nullable=True),
        sa.Column("opening_message_id", sa.Integer(), nullable=True),
        sa.Column("opening_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["lead_id"], ["leads.id"], name=op.f("fk_lead_briefs_lead_id_leads")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lead_briefs")),
        sa.UniqueConstraint("lead_id", name=op.f("uq_lead_briefs_lead_id")),
    )


def downgrade() -> None:
    op.drop_table("lead_briefs")
    op.drop_index(op.f("ix_lead_outcomes_lead_id"), table_name="lead_outcomes")
    op.drop_table("lead_outcomes")
    with op.batch_alter_table("leads") as batch:
        batch.drop_column("lost_at")
