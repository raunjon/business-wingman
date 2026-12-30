"""Workspaces (BW-119): the table, with a default workspace, and `workspace_id` on every table of
business data. Every existing row goes to the default workspace (id 1), through the column's
default. What was unique (a lead's address, a message's and the business's system's ids, a
category's and a stage's setting) is now unique within a workspace.

SQLite adds the plain column in place, but the old uniqueness is part of the tables themselves,
and SQLite can only drop that by rebuilding a table. Other tables point at `leads` and
`messages`, so the rebuild runs with foreign keys off, as SQLite documents, in one transaction
that ends with a check of every reference: it all happens or nothing does.

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-30
"""

import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Table -> its new indexes: the columns after the workspace, spaced ("" is none: an index on the
# workspace alone).
INDEXES = {
    "leads": ("draft_due_at", "stage_due"),
    "messages": ("lead_id",),
    "delivery_reports": ("external_message_id", "received_at"),
    "drafts": ("lead_id", "status"),
    "events": ("status lead_id",),
    "lead_signals": ("lead_id",),
    "lead_interest": ("lead_id",),
    "lead_offerings": ("lead_id",),
    "lead_stages": ("lead_id",),
    "lead_outcomes": ("lead_id",),
    "lead_conversions": ("lead_id",),
    "lead_briefs": ("lead_id",),
    "lead_events": ("lead_id",),
    "template_sends": ("lead_id", "status"),
    "settings_changes": ("",),
    "knowledge_versions": ("",),
    "knowledge_drafts": ("",),
    "knowledge_pulls": ("",),
    "setup_proposals": ("",),
    "template_drafts": ("",),
    "api_keys": ("",),
    "api_calls": ("at", "day"),
    "claude_calls": ("day",),
}
# Table -> the columns that were unique, and now are within a workspace.
UNIQUE = {
    "leads": ("channel", "external_id"),
    "messages": ("channel", "external_id"),
    "lead_outcomes": ("external_id",),
    "lead_events": ("external_id",),
    "template_sends": ("external_id",),
}
# Settings kept as one row, now one row a workspace.
ONE_ROW = ("drafting_settings", "reply_wait_settings", "integration_settings", "sent_offerings")
# Table -> its primary key, which now starts with the workspace.
KEYED = {"category_settings": "category_id", "stage_settings": "stage_id"}
TABLES = (*INDEXES, *ONE_ROW, *KEYED)


def _index_name(prefix: str, table: str, columns: Sequence[str]) -> str:
    return "_".join((prefix, table, "workspace_id", *columns))


def upgrade() -> None:
    sqlite = _begin_on_sqlite()
    broken = _broken_references() if sqlite else []
    op.create_table(
        "workspaces",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "active",
                "suspended",
                name="workspace_status",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_workspaces")),
        sa.UniqueConstraint("slug", name=op.f("uq_workspaces_slug")),
    )
    # Its id is left to the database (the first is 1), so Postgres's sequence moves past it.
    workspaces = sa.table(
        "workspaces",
        sa.column("slug", sa.String),
        sa.column("name", sa.String),
        sa.column("status", sa.String),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(
        workspaces,
        [
            {
                "slug": "default",
                "name": "Default",
                "status": "active",
                "created_at": datetime.now(UTC),
            }
        ],
    )

    # The default fills the rows there are; it stays, for rows written with plain SQL.
    for table in TABLES:
        op.add_column(
            table, sa.Column("workspace_id", sa.Integer(), nullable=False, server_default="1")
        )

    for table, columns in UNIQUE.items():
        old = f"uq_{table}_{'_'.join(columns)}"
        if sqlite:
            _rebuild(table, _without_unique(old))
        else:
            op.drop_constraint(op.f(old), table, type_="unique")
        op.create_index(
            _index_name("uq", table, columns), table, ["workspace_id", *columns], unique=True
        )
    for table in ONE_ROW:
        op.create_index(_index_name("uq", table, ()), table, ["workspace_id"], unique=True)
        if not sqlite:
            # The row was written with id 1, which its sequence never counted: move past it, so
            # another workspace's row doesn't get the same id.
            op.execute(
                f"SELECT setval(pg_get_serial_sequence('{table}', 'id'),"  # noqa: S608
                f" (SELECT COALESCE(MAX(id), 1) FROM {table}))"
            )
    for table, key in KEYED.items():
        _change_key(sqlite, table, (key,), ("workspace_id", key))
    for table, indexes in INDEXES.items():
        for columns in map(str.split, indexes):
            op.create_index(
                _index_name("ix", table, columns),
                table,
                ["workspace_id", *columns],
            )
    if sqlite and _broken_references() != broken:
        raise RuntimeError("0036 would leave rows pointing at missing ones; nothing was changed")


def downgrade() -> None:
    """Only while everything is in the default workspace: without `workspace_id`, another
    workspace's rows would become the default one's."""
    bind = op.get_bind()
    for table in TABLES:
        others = sa.text(f"SELECT 1 FROM {table} WHERE workspace_id <> 1 LIMIT 1")  # noqa: S608
        if bind.execute(others).first() is not None:
            raise RuntimeError(f"can't undo 0036: {table} has rows of another workspace")

    sqlite = _begin_on_sqlite()
    broken = _broken_references() if sqlite else []
    for table, indexes in INDEXES.items():
        for columns in map(str.split, indexes):
            op.drop_index(_index_name("ix", table, columns), table_name=table)
    for table, key in KEYED.items():
        _change_key(sqlite, table, ("workspace_id", key), (key,))
    for table in ONE_ROW:
        # 0035's code reads only id 1; a row cleared and saved again since may have another.
        op.execute(f"UPDATE {table} SET id = 1")  # noqa: S608
        op.drop_index(_index_name("uq", table, ()), table_name=table)
    for table, columns in UNIQUE.items():
        op.drop_index(_index_name("uq", table, columns), table_name=table)
        old = f"uq_{table}_{'_'.join(columns)}"
        if sqlite:
            _rebuild(table, _with_unique(old, columns))
        else:
            op.create_unique_constraint(op.f(old), table, list(columns))
    for table in TABLES:
        op.drop_column(table, "workspace_id")
    op.drop_table("workspaces")
    if sqlite and _broken_references() != broken:
        raise RuntimeError("0036 would leave rows pointing at missing ones; nothing was changed")


def _change_key(sqlite: bool, table: str, old: tuple[str, ...], new: tuple[str, ...]) -> None:
    name = f"pk_{table}"
    if sqlite:
        _rebuild(table, _with_key(name, new))
    else:
        op.drop_constraint(op.f(name), table, type_="primary")
        op.create_primary_key(op.f(name), table, list(new))


# SQLite only, below.


def _begin_on_sqlite() -> bool:
    """On SQLite: foreign keys off, and a transaction that the migration's own commit ends (the
    driver starts none for schema changes). They stay off for the rest of this connection, which
    only runs migrations. False on another database."""
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return False
    # Ignored inside a transaction, so first.
    bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
    if bind.exec_driver_sql("PRAGMA foreign_keys").scalar():
        raise RuntimeError("0036 must start outside a transaction")
    bind.exec_driver_sql("BEGIN IMMEDIATE")
    return True


def _rebuild(table: str, change: Callable[[str], str]) -> None:
    """Make `table` again from its own stored definition with `change` applied, so its columns,
    checks and foreign keys stay exactly as they are, and give it back its rows and indexes."""
    bind = op.get_bind()
    definition = bind.execute(
        sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :t"), {"t": table}
    ).scalar_one()
    indexes = bind.execute(
        sa.text(
            "SELECT sql FROM sqlite_master"
            " WHERE type = 'index' AND tbl_name = :t AND sql IS NOT NULL"
        ),
        {"t": table},
    ).scalars()
    recreate = list(indexes)
    temporary = f"_new_{table}"
    made, found = re.subn(
        rf'^CREATE TABLE\s+"?{table}"?', f'CREATE TABLE "{temporary}"', change(definition)
    )
    if found != 1:
        raise RuntimeError(f"unexpected definition of {table}")
    bind.exec_driver_sql(made)
    bind.exec_driver_sql(f'INSERT INTO "{temporary}" SELECT * FROM "{table}"')  # noqa: S608
    bind.exec_driver_sql(f'DROP TABLE "{table}"')
    bind.exec_driver_sql(f'ALTER TABLE "{temporary}" RENAME TO "{table}"')
    for sql in recreate:
        bind.exec_driver_sql(sql)


def _without_unique(name: str) -> Callable[[str], str]:
    return _replacing(rf',\s*CONSTRAINT "?{name}"? UNIQUE \([^)]*\)', "")


def _with_unique(name: str, columns: Sequence[str]) -> Callable[[str], str]:
    return _replacing(r"\)\s*$", f", CONSTRAINT {name} UNIQUE ({', '.join(columns)}))")


def _with_key(name: str, columns: Sequence[str]) -> Callable[[str], str]:
    return _replacing(
        rf'CONSTRAINT "?{name}"? PRIMARY KEY \([^)]*\)',
        f"CONSTRAINT {name} PRIMARY KEY ({', '.join(columns)})",
    )


def _replacing(pattern: str, new: str) -> Callable[[str], str]:
    def change(definition: str) -> str:
        changed, found = re.subn(pattern, new, definition)
        if found != 1:
            raise RuntimeError(f"no {pattern} in {definition}")
        return changed

    return change


def _broken_references() -> list[tuple]:
    """Rows pointing at a missing row: (table, row, table pointed at)."""
    rows = op.get_bind().exec_driver_sql("PRAGMA foreign_key_check").all()
    return sorted((r[0], r[1], r[2]) for r in rows)
