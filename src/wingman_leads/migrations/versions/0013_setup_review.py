"""Setup proposals remember what the owner decided on each change (BW-68).

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("setup_proposals") as batch:
        batch.add_column(sa.Column("decisions", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("seen", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("setup_proposals") as batch:
        batch.drop_column("seen")
        batch.drop_column("decisions")
