"""Conversions (BW-82): a lead converted, once per offering, and how far each lead's messages
have been looked at for the confirmation template.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

HOW = ("sent", "reported", "desk", "api")


def upgrade() -> None:
    with op.batch_alter_table("leads") as batch:
        batch.add_column(sa.Column("conversion_checked_up_to", sa.Integer(), nullable=True))
    op.create_table(
        "lead_conversions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column("offering_id", sa.String(length=64), nullable=False),
        sa.Column(
            "how",
            sa.Enum(*HOW, name="conversion_how", native_enum=False, create_constraint=True),
            nullable=False,
        ),
        sa.Column("message_id", sa.Integer(), nullable=True),
        sa.Column("converted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["lead_id"], ["leads.id"], name=op.f("fk_lead_conversions_lead_id_leads")
        ),
        sa.ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name=op.f("fk_lead_conversions_message_id_messages")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lead_conversions")),
        sa.UniqueConstraint(
            "lead_id", "offering_id", name=op.f("uq_lead_conversions_lead_id_offering_id")
        ),
    )
    op.create_index(op.f("ix_lead_conversions_lead_id"), "lead_conversions", ["lead_id"])
    # Leads already sent a template: looked at again by the stage engine, which finds a
    # confirmation sent before this release (which template confirms is in the knowledge).
    op.execute(
        sa.text(
            "UPDATE leads SET stage_due = :due WHERE id IN "
            "(SELECT lead_id FROM messages WHERE direction = 'out' AND template IS NOT NULL)"
        ).bindparams(due=True)
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_lead_conversions_lead_id"), table_name="lead_conversions")
    op.drop_table("lead_conversions")
    with op.batch_alter_table("leads") as batch:
        batch.drop_column("conversion_checked_up_to")
