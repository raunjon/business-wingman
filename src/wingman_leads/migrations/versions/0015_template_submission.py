"""Template drafts submitted to WhatsApp and their review (BW-70).

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = [
    ("meta_id", sa.String(length=40)),
    ("meta_status", sa.String(length=20)),
    ("meta_reason", sa.Text()),
    ("meta_category", sa.String(length=20)),
    ("submitted_at", sa.DateTime(timezone=True)),
    ("decided_at", sa.DateTime(timezone=True)),
    ("added_version", sa.String(length=64)),
]


def upgrade() -> None:
    with op.batch_alter_table("template_drafts") as batch:
        for name, kind in COLUMNS:
            batch.add_column(sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("template_drafts") as batch:
        for name, _ in reversed(COLUMNS):
            batch.drop_column(name)
