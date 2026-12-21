"""Unread chats: the newest message the owner has seen in each chat.

Existing chats start as read (seen up to their newest message), so the upgrade doesn't light up
every chat at once.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("leads") as batch:
        batch.add_column(sa.Column("owner_seen_up_to_message_id", sa.Integer(), nullable=True))
    op.execute(
        "UPDATE leads SET owner_seen_up_to_message_id ="
        " (SELECT max(messages.id) FROM messages WHERE messages.lead_id = leads.id)"
    )


def downgrade() -> None:
    with op.batch_alter_table("leads") as batch:
        batch.drop_column("owner_seen_up_to_message_id")
