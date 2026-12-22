"""How interested each lead looks, and each change of it (BW-76).

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _level(name: str = "interest_level") -> sa.Enum:
    # Each CHECK needs its own name: Postgres wants them unique within a table.
    return sa.Enum("warm", "cool", "cold", name=name, native_enum=False, create_constraint=True)


def upgrade() -> None:
    with op.batch_alter_table("leads") as batch:
        # Plain text: a CHECK would make SQLite rebuild `leads`, which the tables pointing at it
        # forbid. The snapshots below keep the CHECK.
        batch.add_column(sa.Column("interest", sa.String(length=4), nullable=True))
        batch.add_column(sa.Column("interest_reasons", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("interest_rules_version", sa.String(length=16), nullable=True))
        batch.add_column(
            sa.Column("interest_checked_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch.add_column(sa.Column("interest_revision", sa.Integer(), nullable=True))
    op.create_table(
        "lead_interest",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column("level", _level(), nullable=False),
        sa.Column("reasons", sa.JSON(), nullable=False),
        sa.Column("rules_version", sa.String(length=16), nullable=False),
        sa.Column("previous_level", _level("interest_previous_level"), nullable=True),
        sa.Column("previous_reasons", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["lead_id"], ["leads.id"], name=op.f("fk_lead_interest_lead_id_leads")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lead_interest")),
    )
    op.create_index(op.f("ix_lead_interest_lead_id"), "lead_interest", ["lead_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_lead_interest_lead_id"), table_name="lead_interest")
    op.drop_table("lead_interest")
    with op.batch_alter_table("leads") as batch:
        batch.drop_column("interest_revision")
        batch.drop_column("interest_checked_at")
        batch.drop_column("interest_rules_version")
        batch.drop_column("interest_reasons")
        batch.drop_column("interest")
