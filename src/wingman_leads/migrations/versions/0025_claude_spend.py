"""Claude spend per API key (BW-85): every Claude call with its cost and the key that caused it,
the key on messages passed in through the API, and a cost on drafts. Existing drafts and setup
proposals are priced from their stored tokens and recorded as Wingman's own spend.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-23
"""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KIND = ("draft", "opening", "setup", "template_draft")
# List prices (USD per million tokens, input / output) when this migration was written, kept
# here so the backfill doesn't change if the app's price list does.
PRICES = {
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10")),
    "claude-opus-5-5": (Decimal("4"), Decimal("20")),
}


def price(model, read, written, cache_read, cache_write) -> float | None:
    if model not in PRICES:
        return None
    into, out = PRICES[model]
    cost = (
        (read or 0) * into
        + (written or 0) * out
        + (cache_read or 0) * into * Decimal("0.1")
        + (cache_write or 0) * into * Decimal("1.25")
    ) / Decimal(1_000_000)
    return float(cost)


def upgrade() -> None:
    op.create_table(
        "claude_calls",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("api_key_id", sa.Integer(), nullable=True),
        sa.Column(
            "kind",
            sa.Enum(*KIND, name="claude_call_kind", native_enum=False, create_constraint=True),
            nullable=False,
        ),
        sa.Column("ref_id", sa.Integer(), nullable=True),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_write_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_usd", sa.Float(), nullable=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.ForeignKeyConstraint(
            ["api_key_id"], ["api_keys.id"], name=op.f("fk_claude_calls_api_key_id_api_keys")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_claude_calls")),
    )
    op.create_index(op.f("ix_claude_calls_api_key_id"), "claude_calls", ["api_key_id"])
    op.create_index(op.f("ix_claude_calls_day"), "claude_calls", ["day"])
    with op.batch_alter_table("messages") as batch:
        batch.add_column(sa.Column("api_key_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            op.f("fk_messages_api_key_id_api_keys"), "api_keys", ["api_key_id"], ["id"]
        )
    with op.batch_alter_table("drafts") as batch:
        batch.add_column(sa.Column("cost_usd", sa.Float(), nullable=True))
    _backfill()


def _backfill() -> None:
    """Price old drafts, and record them and old setup runs as Wingman's own spend (which key,
    if any, caused them wasn't kept). Template drafts kept no tokens per call: left out."""
    bind = op.get_bind()
    calls = sa.table(
        "claude_calls",
        sa.column("kind", sa.String),
        sa.column("ref_id", sa.Integer),
        sa.column("model", sa.String),
        sa.column("input_tokens", sa.Integer),
        sa.column("output_tokens", sa.Integer),
        sa.column("cache_read_tokens", sa.Integer),
        sa.column("cache_write_tokens", sa.Integer),
        sa.column("cost_usd", sa.Float),
        sa.column("at", sa.DateTime(timezone=True)),
        sa.column("day", sa.Date),
    )
    tokens = "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens"
    for table, kind in (("drafts", "draft"), ("setup_proposals", "setup")):
        rows = bind.execute(
            sa.text(f"SELECT id, model, {tokens}, created_at FROM {table}")  # noqa: S608
        ).all()
        for rid, model, read, written, cache_read, cache_write, at in rows:
            cost = price(model, read, written, cache_read, cache_write)
            if table == "drafts":
                bind.execute(
                    sa.text("UPDATE drafts SET cost_usd = :cost WHERE id = :id"),
                    {"cost": cost, "id": rid},
                )
            if not any((read, written, cache_read, cache_write)):
                continue
            if isinstance(at, str):  # SQLite hands back text from a raw query
                at = datetime.fromisoformat(at)
            bind.execute(
                calls.insert().values(
                    kind=kind,
                    ref_id=rid,
                    model=model,
                    input_tokens=read or 0,
                    output_tokens=written or 0,
                    cache_read_tokens=cache_read or 0,
                    cache_write_tokens=cache_write or 0,
                    cost_usd=cost,
                    at=at,
                    day=at.date(),
                )
            )


def downgrade() -> None:
    with op.batch_alter_table("drafts") as batch:
        batch.drop_column("cost_usd")
    with op.batch_alter_table("messages") as batch:
        batch.drop_constraint(op.f("fk_messages_api_key_id_api_keys"), type_="foreignkey")
        batch.drop_column("api_key_id")
    op.drop_index(op.f("ix_claude_calls_day"), table_name="claude_calls")
    op.drop_index(op.f("ix_claude_calls_api_key_id"), table_name="claude_calls")
    op.drop_table("claude_calls")
