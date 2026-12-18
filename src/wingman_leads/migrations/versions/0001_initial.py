"""Initial schema: leads, messages, drafts and category settings.

Revision ID: 0001
Revises:
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def choice(name: str, *values: str) -> sa.Enum:
    """VARCHAR + CHECK, matching `_choice` in db/models.py (no native Postgres enum)."""
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True)


def timestamp() -> sa.DateTime:
    return sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "category_settings",
        sa.Column("category_id", sa.String(length=64), nullable=False),
        sa.Column("mode", choice("mode", "approval", "auto"), nullable=False),
        sa.Column("changed_at", timestamp(), nullable=False),
        sa.PrimaryKeyConstraint("category_id", name=op.f("pk_category_settings")),
    )

    op.create_table(
        "leads",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("external_id", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("created_at", timestamp(), nullable=False),
        sa.Column("last_inbound_at", timestamp(), nullable=True),
        sa.Column("draft_due_at", timestamp(), nullable=True),
        sa.Column("draft_claimed_at", timestamp(), nullable=True),
        sa.Column("resolved_up_to_message_id", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_leads")),
        sa.UniqueConstraint("channel", "external_id", name=op.f("uq_leads_channel_external_id")),
    )
    op.create_index(op.f("ix_leads_draft_due_at"), "leads", ["draft_due_at"])

    op.create_table(
        "drafts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            choice(
                "status",
                "pending",
                "sent",
                "sent_edited",
                "auto_sent",
                "replied_by_owner",
                "handled_outside",
                "superseded",
                "expired",
            ),
            nullable=False,
        ),
        sa.Column("categories", sa.JSON(), nullable=False),
        sa.Column("reply", sa.Text(), nullable=False),
        sa.Column("final_text", sa.Text(), nullable=True),
        sa.Column("citations", sa.JSON(), nullable=False),
        sa.Column("needs_human", sa.Boolean(), nullable=False),
        sa.Column("needs_human_reason", sa.Text(), nullable=False),
        sa.Column("check_failures", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("knowledge_version", sa.String(length=64), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_write_tokens", sa.Integer(), nullable=False),
        sa.Column("covers_up_to_message_id", sa.Integer(), nullable=False),
        sa.Column("created_at", timestamp(), nullable=False),
        sa.Column("decided_at", timestamp(), nullable=True),
        sa.ForeignKeyConstraint(["lead_id"], ["leads.id"], name=op.f("fk_drafts_lead_id_leads")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_drafts")),
    )
    op.create_index(op.f("ix_drafts_lead_id"), "drafts", ["lead_id"])
    op.create_index(op.f("ix_drafts_status"), "drafts", ["status"])

    op.create_table(
        "messages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("external_id", sa.String(length=255), nullable=True),
        sa.Column("direction", choice("direction", "in", "out"), nullable=False),
        sa.Column("kind", choice("kind", "text", "other"), nullable=False),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("sender", choice("sender", "lead", "assistant", "owner", "api"), nullable=False),
        sa.Column("draft_id", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("created_at", timestamp(), nullable=False),
        sa.ForeignKeyConstraint(
            ["draft_id"], ["drafts.id"], name=op.f("fk_messages_draft_id_drafts")
        ),
        sa.ForeignKeyConstraint(["lead_id"], ["leads.id"], name=op.f("fk_messages_lead_id_leads")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_messages")),
        sa.UniqueConstraint("channel", "external_id", name=op.f("uq_messages_channel_external_id")),
    )
    op.create_index(op.f("ix_messages_lead_id"), "messages", ["lead_id"])


def downgrade() -> None:
    op.drop_table("messages")
    op.drop_table("drafts")
    op.drop_table("leads")
    op.drop_table("category_settings")
