"""Trying the knowledge draft (BW-114) costs Claude calls: a new kind, `draft_try`, for them.
A wider CHECK only; nothing to backfill.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BEFORE = ("draft", "opening", "setup", "template_draft")
_AFTER = (*_BEFORE, "draft_try")


def _kind(values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(*values, name="claude_call_kind", native_enum=False, create_constraint=True)


def upgrade() -> None:
    # Nothing points at claude_calls, so SQLite can rebuild it for the wider CHECK.
    with op.batch_alter_table("claude_calls") as batch:
        batch.alter_column("kind", existing_type=_kind(_BEFORE), type_=_kind(_AFTER))


def downgrade() -> None:
    # The spend stays counted, as the nearest kind: a draft.
    op.execute("UPDATE claude_calls SET kind = 'draft' WHERE kind = 'draft_try'")
    with op.batch_alter_table("claude_calls") as batch:
        batch.alter_column("kind", existing_type=_kind(_AFTER), type_=_kind(_BEFORE))
