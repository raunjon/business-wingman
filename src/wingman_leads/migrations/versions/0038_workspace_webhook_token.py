"""Each workspace's own WhatsApp webhook path (BW-123): a random token, unique, made here for the
workspaces there are. A plain column with an index, so SQLite doesn't rebuild the table; nullable,
as a column added to rows has no value until they are filled in below.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-30
"""

import secrets
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "uq_workspaces_webhook_token"


def upgrade() -> None:
    op.add_column("workspaces", sa.Column("webhook_token", sa.String(length=64), nullable=True))
    workspaces = sa.table(
        "workspaces", sa.column("id", sa.Integer), sa.column("webhook_token", sa.String)
    )
    connection = op.get_bind()
    for (workspace_id,) in connection.execute(sa.select(workspaces.c.id)).all():
        connection.execute(
            workspaces.update()
            .where(workspaces.c.id == workspace_id)
            .values(webhook_token=secrets.token_urlsafe(32))
        )
    op.create_index(INDEX, "workspaces", ["webhook_token"], unique=True)


def downgrade() -> None:
    op.drop_index(INDEX, table_name="workspaces")
    op.drop_column("workspaces", "webhook_token")
