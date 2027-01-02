"""Claude per workspace (BW-125): who paid for each call (`claude_calls.paid_by`), and what each
workspace was told about its account (`claude_accounts`). Every call so far was made with the
process's one key, so existing rows are the host's.

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    paid_by = sa.Enum(
        "own", "host", name="claude_call_paid_by", native_enum=False, create_constraint=True
    )
    # Nothing points at claude_calls, so SQLite can rebuild it for the CHECK.
    with op.batch_alter_table("claude_calls") as batch:
        batch.add_column(sa.Column("paid_by", paid_by, nullable=False, server_default="host"))
    op.create_table(
        "claude_accounts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("budget_month", sa.Date(), nullable=True),
        sa.Column("refused_key", sa.String(length=64), nullable=True),
        sa.Column("refused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_claude_accounts")),
    )
    op.create_index(
        "uq_claude_accounts_workspace_id", "claude_accounts", ["workspace_id"], unique=True
    )


def downgrade() -> None:
    op.drop_index("uq_claude_accounts_workspace_id", table_name="claude_accounts")
    op.drop_table("claude_accounts")
    with op.batch_alter_table("claude_calls") as batch:
        batch.drop_constraint(op.f("ck_claude_calls_claude_call_paid_by"), type_="check")
        batch.drop_column("paid_by")
