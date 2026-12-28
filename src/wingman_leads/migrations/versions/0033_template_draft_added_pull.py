"""The knowledge pull request a submitted template draft was written into (BW-116). A plain
nullable column (no foreign key, so SQLite needn't rebuild template_drafts); nothing to
backfill: drafts already in templates.yaml have added_version.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("template_drafts") as batch:
        batch.add_column(sa.Column("added_pull_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("template_drafts") as batch:
        batch.drop_column("added_pull_id")
