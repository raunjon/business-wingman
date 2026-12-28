"""Reply buttons (BW-94): the tap buttons a draft carries from its cited FAQ, and those sent
under an outbound message. Plain nullable columns: existing drafts and messages have none, so
there is nothing to backfill.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("drafts", sa.Column("buttons", sa.JSON(), nullable=True))
    op.add_column("messages", sa.Column("buttons", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("messages", "buttons")
    op.drop_column("drafts", "buttons")
