"""What was last announced about each template draft (BW-89): the Meta status and category sent
as `template.status_changed`, so a decision recorded before its event was written is still sent
when Meta delivers it again. Drafts already with Meta count as announced, so the upgrade sends
nothing about old decisions.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A plain column: adding a constraint would make SQLite rebuild the table.
    op.add_column("template_drafts", sa.Column("announced", sa.String(64), nullable=True))
    op.execute(
        "UPDATE template_drafts SET announced = meta_status || '|' || COALESCE(meta_category, '')"
        " WHERE meta_status IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column("template_drafts", "announced")
