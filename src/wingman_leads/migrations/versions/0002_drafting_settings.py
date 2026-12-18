"""Drafting settings: the model and effort chosen on the Settings page.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "drafting_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column(
            "effort",
            sa.Enum(
                "low", "medium", "high", name="effort", native_enum=False, create_constraint=True
            ),
            nullable=False,
        ),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_drafting_settings")),
    )


def downgrade() -> None:
    op.drop_table("drafting_settings")
