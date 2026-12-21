"""Outbound messages record how far they got: sent, delivered, read or failed.

Messages sent before this (all through the simulator) count as delivered.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _statuses() -> sa.Enum:
    return sa.Enum(
        "sent",
        "delivered",
        "read",
        "failed",
        name="delivery_status",
        native_enum=False,
        create_constraint=True,
    )


def upgrade() -> None:
    with op.batch_alter_table("messages") as batch:
        batch.add_column(sa.Column("delivery_status", _statuses(), nullable=True))
        batch.add_column(sa.Column("delivery_status_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("delivery_error_code", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("delivery_error", sa.Text(), nullable=True))
    op.execute(
        "UPDATE messages SET delivery_status = 'delivered', delivery_status_at = created_at "
        "WHERE direction = 'out'"
    )


def downgrade() -> None:
    with op.batch_alter_table("messages") as batch:
        batch.drop_column("delivery_error")
        batch.drop_column("delivery_error_code")
        batch.drop_column("delivery_status_at")
        # Plain text first, which drops the CHECK on its values: SQLite rebuilds the table, and
        # a CHECK naming a dropped column would break the rebuild.
        batch.alter_column(
            "delivery_status", existing_type=_statuses(), type_=sa.String(9), nullable=True
        )
        batch.drop_column("delivery_status")
