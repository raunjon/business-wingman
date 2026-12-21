"""Outbound messages record how far they got: sent, delivered, read or failed.

Messages sent before this (all through the simulator) count as delivered. Reports that arrive
before their message is stored wait in `delivery_reports`; `leads.handled_at` records when the
owner last marked a lead handled outside the chat.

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


def _statuses(name: str = "delivery_status") -> sa.Enum:
    return sa.Enum(
        "sent",
        "delivered",
        "read",
        "failed",
        name=name,
        native_enum=False,
        create_constraint=True,
    )


def upgrade() -> None:
    with op.batch_alter_table("messages") as batch:
        batch.add_column(sa.Column("delivery_status", _statuses(), nullable=True))
        batch.add_column(sa.Column("delivery_status_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("delivery_error_code", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("delivery_error", sa.Text(), nullable=True))
    with op.batch_alter_table("leads") as batch:
        batch.add_column(sa.Column("handled_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "delivery_reports",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(32), nullable=False),
        sa.Column("external_message_id", sa.String(255), nullable=False),
        sa.Column("status", _statuses("report_status"), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("error_code", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_delivery_reports")),
    )
    op.create_index(
        op.f("ix_delivery_reports_external_message_id"),
        "delivery_reports",
        ["external_message_id"],
    )
    op.create_index(op.f("ix_delivery_reports_received_at"), "delivery_reports", ["received_at"])
    op.execute(
        "UPDATE messages SET delivery_status = 'delivered', delivery_status_at = created_at "
        "WHERE direction = 'out'"
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_delivery_reports_received_at"), table_name="delivery_reports")
    op.drop_index(op.f("ix_delivery_reports_external_message_id"), table_name="delivery_reports")
    op.drop_table("delivery_reports")
    with op.batch_alter_table("leads") as batch:
        batch.drop_column("handled_at")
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
