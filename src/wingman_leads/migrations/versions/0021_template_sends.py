"""Templates Wingman sends Cloud API leads, and each stage's approval/auto mode (BW-81).

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUSES = (
    "pending",
    "sent",
    "sent_edited",
    "auto_sent",
    "dismissed",
    "superseded",
    "unclear",
)
SOURCES = ("stage", "desk", "api")
MODES = ("approval", "auto")


def _enum(values: tuple[str, ...], name: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True)


def upgrade() -> None:
    op.create_table(
        "template_sends",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column("template", sa.String(length=255), nullable=False),
        sa.Column("language", sa.String(length=32), nullable=False),
        sa.Column("source", _enum(SOURCES, "template_send_source"), nullable=False),
        sa.Column("stage", sa.String(length=64), nullable=True),
        sa.Column("status", _enum(STATUSES, "template_send_status"), nullable=False),
        sa.Column("proposed", sa.JSON(), nullable=False),
        sa.Column("values", sa.JSON(), nullable=False),
        sa.Column("send_error", sa.Text(), nullable=True),
        sa.Column("message_id", sa.Integer(), nullable=True),
        sa.Column("external_id", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", sa.String(length=32), nullable=True),
        sa.ForeignKeyConstraint(
            ["lead_id"], ["leads.id"], name=op.f("fk_template_sends_lead_id_leads")
        ),
        sa.ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name=op.f("fk_template_sends_message_id_messages")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_template_sends")),
        sa.UniqueConstraint("external_id", name=op.f("uq_template_sends_external_id")),
    )
    op.create_index(op.f("ix_template_sends_lead_id"), "template_sends", ["lead_id"])
    op.create_index(op.f("ix_template_sends_stage"), "template_sends", ["stage"])
    op.create_index(op.f("ix_template_sends_status"), "template_sends", ["status"])
    op.create_table(
        "stage_settings",
        sa.Column("stage_id", sa.String(length=64), nullable=False),
        sa.Column("mode", _enum(MODES, "stage_mode"), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("stage_id", name=op.f("pk_stage_settings")),
    )


def downgrade() -> None:
    op.drop_table("stage_settings")
    op.drop_index(op.f("ix_template_sends_status"), table_name="template_sends")
    op.drop_index(op.f("ix_template_sends_stage"), table_name="template_sends")
    op.drop_index(op.f("ix_template_sends_lead_id"), table_name="template_sends")
    op.drop_table("template_sends")
