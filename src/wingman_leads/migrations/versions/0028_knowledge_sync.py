"""Knowledge from a GitHub repo (BW-111): a version kept by a sync records its commit, and `sync`
is a new way a version goes live. A new nullable column; nothing to backfill (no version came
from a repo before).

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

_BEFORE = ("start", "save", "reload", "restore")
_AFTER = (*_BEFORE, "sync")


def _how(values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(*values, name="knowledge_how", native_enum=False, create_constraint=True)


def upgrade() -> None:
    # Nothing points at knowledge_versions, so SQLite can rebuild it for the wider CHECK.
    with op.batch_alter_table("knowledge_versions") as batch:
        batch.add_column(sa.Column("commit", sa.String(64), nullable=True))
        batch.alter_column("how", existing_type=_how(_BEFORE), type_=_how(_AFTER))


def downgrade() -> None:
    # A synced version stays in the history, as the nearest older way: a Reload.
    op.execute("UPDATE knowledge_versions SET how = 'reload' WHERE how = 'sync'")
    with op.batch_alter_table("knowledge_versions") as batch:
        batch.alter_column("how", existing_type=_how(_AFTER), type_=_how(_BEFORE))
        batch.drop_column("commit")
