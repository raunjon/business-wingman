"""0036 (BW-119) puts an existing database's rows in the default workspace."""

import re
from io import StringIO
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from wingman_leads.assistant.drafter import FakeDrafter
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.db.base import make_engine, make_session_factory
from wingman_leads.db.migrate import MIGRATIONS
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.settings import Settings
from wingman_leads.web.app import AppDeps, create_app

EVENTCO = Path(__file__).resolve().parents[2] / "examples" / "eventco"
PASSWORD = "correct horse"
AT = "2026-12-20 10:00:00.000000"
# Rows that point at each other, as 0035 stores them.
ROWS = {
    "leads": [
        dict(id=1, channel="simulator", external_id="a", display_name="Asha", source="live"),
        dict(id=2, channel="whatsapp_cloud", external_id="a", display_name="Ravi", source="live"),
    ],
    "api_keys": [dict(id=1, name="CRM", source="dashboard", secret_hash="h", hint="wm")],
    "messages": [
        dict(
            id=1, lead_id=1, channel="simulator", external_id="m1", direction="in", kind="text",
            body="Hi", sender="lead", source="live", draft_id=None, api_key_id=1,
        ),
        dict(
            id=2, lead_id=1, channel="simulator", external_id=None, direction="out", kind="text",
            body="Hello", sender="assistant", source="live", draft_id=1, api_key_id=None,
        ),
    ],
    "drafts": [
        dict(
            id=1, lead_id=1, status="sent", categories="[]", reply="Hello", citations="[]",
            needs_human=False, needs_human_reason="", check_failures="[]", model="fake",
            prompt_version="p1", knowledge_version="v1", input_tokens=0, output_tokens=0,
            cache_read_tokens=0, cache_write_tokens=0, covers_up_to_message_id=1,
        ),
    ],
    "events": [
        dict(
            id=1, event_id="e1", type="draft.created", lead_id=1, payload="{}", status="pending",
            attempts=0,
        ),
    ],
    "lead_signals": [
        dict(id=1, lead_id=1, type="interested", strength="clear", quote="Hi", message_id=1),
    ],
    "lead_events": [dict(id=1, lead_id=1, external_id="x1", event="paid", occurred_at=AT)],
    "lead_outcomes": [
        dict(
            id=1, lead_id=1, outcome="maybe", reason="", source="api", external_id="o1",
        ),
    ],
    "template_sends": [
        dict(
            id=1, lead_id=1, template="t", language="en", source="api", status="sent",
            proposed="{}", values="{}", message_id=2, external_id="s1",
        ),
    ],
    "knowledge_versions": [dict(id=1, version="v1", went_live_at=AT, how="start", files="{}")],
    "claude_calls": [
        dict(
            id=1, api_key_id=1, kind="draft", ref_id=1, model="fake", input_tokens=0,
            output_tokens=0, cache_read_tokens=0, cache_write_tokens=0, at=AT, day="2026-12-20",
        ),
    ],
    "category_settings": [dict(category_id="price", mode="auto", changed_at=AT)],
    "stage_settings": [dict(stage_id="welcome", mode="auto", changed_at=AT)],
    "drafting_settings": [
        dict(id=1, model="claude-haiku-5-5", effort="low", changed_at=AT),
    ],
}  # fmt: skip


def config_for(url: str, output=None) -> Config:
    config = Config(output_buffer=output)
    config.set_main_option("script_location", str(MIGRATIONS))
    config.set_main_option("sqlalchemy.url", url)
    return config


def single_tenant(file: Path) -> tuple[str, Config, Engine]:
    """A database at 0035 holding `ROWS`: its URL, its alembic config and an engine on it."""
    url = f"sqlite:///{file}"
    config = config_for(url)
    command.upgrade(config, "0035")
    engine = create_engine(url)
    with engine.begin() as conn:
        for table, rows in ROWS.items():
            columns = {c["name"] for c in inspect(conn).get_columns(table)}
            for row in rows:
                row = dict(row)
                if "created_at" in columns:
                    row["created_at"] = AT
                if "changed" in columns:
                    row["changed"] = "[]"
                names = ", ".join(f'"{name}"' for name in row)
                marks = ", ".join(f":{name}" for name in row)
                conn.execute(text(f"INSERT INTO {table} ({names}) VALUES ({marks})"), row)
    return url, config, engine


@pytest.fixture
def before(tmp_path):
    """See `single_tenant`."""
    url, config, engine = single_tenant(tmp_path / "m.db")
    yield url, config, engine
    engine.dispose()


def contents(engine: Engine) -> dict[str, list[dict]]:
    with engine.connect() as conn:
        return {
            table: [dict(r) for r in conn.execute(text(f"SELECT * FROM {table}")).mappings()]
            for table in ROWS
        }


def schema(engine: Engine) -> dict[str, str]:
    """Every table's and index's definition, as its parts: spacing, quoting and order aside."""
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
        return {
            name: sorted(part.strip() for part in re.sub(r'["\s()]+', " ", sql).split(","))
            for name, sql in rows
        }


def test_every_row_ends_in_the_default_workspace(before):
    _, config, engine = before
    old = contents(engine)

    command.upgrade(config, "0036")

    new = contents(engine)
    assert all(row.pop("workspace_id") == 1 for rows in new.values() for row in rows)
    assert new == old
    with engine.connect() as conn:
        spaces = conn.execute(text("SELECT id, slug, name, status FROM workspaces")).all()
        assert spaces == [(1, "default", "Default", "active")]
        assert conn.execute(text("PRAGMA foreign_key_check")).all() == []


def test_checks_references_and_indexes_survive_the_rebuild(before):
    _, config, engine = before
    old = {t: inspect(engine).get_foreign_keys(t) for t in ROWS}

    command.upgrade(config, "0036")

    now = inspect(engine)
    assert {t: now.get_foreign_keys(t) for t in ROWS} == old
    assert "ix_messages_lead_id" in {i["name"] for i in now.get_indexes("messages")}
    with engine.connect() as conn, pytest.raises(IntegrityError, match="CHECK"):
        conn.execute(text("UPDATE messages SET direction = 'sideways'"))


def test_uniqueness_is_within_a_workspace_afterwards(before):
    _, config, engine = before
    command.upgrade(config, "0036")
    insert = text(
        "INSERT INTO leads (workspace_id, channel, external_id, source, created_at)"
        f" VALUES (:w, 'simulator', 'a', 'live', '{AT}')"
    )
    with engine.begin() as conn:
        conn.execute(insert, {"w": 2})
    with engine.connect() as conn, pytest.raises(IntegrityError, match="UNIQUE"):
        conn.execute(insert, {"w": 1})


def test_the_app_starts_on_an_upgraded_database(before):
    url, config, engine = before
    command.upgrade(config, "head")
    settings = Settings(dashboard_password=PASSWORD, session_secret="test", _env_file=None)
    own = make_engine(url)
    deps = AppDeps(
        settings=settings,
        holder=KnowledgeHolder(EVENTCO),
        core=MessagingCore({"simulator": SimulatorChannel()}, lambda: 0),
        session_factory=make_session_factory(own),
        drafter=FakeDrafter([]),
        notifier=None,
    )
    with TestClient(create_app(deps, start_worker=False)) as client:
        client.post("/login", data={"password": PASSWORD})
        page = client.get("/leads")
        assert page.status_code == 200 and "Asha" in page.text
        assert "Hello" in client.get("/leads/1").text
    own.dispose()


def test_a_failed_upgrade_changes_nothing(before):
    _, config, engine = before
    with engine.begin() as conn:
        # In the way of an index the upgrade makes last.
        conn.execute(text("CREATE INDEX ix_claude_calls_workspace_id_day ON claude_calls (day)"))
    old, rows = schema(engine), contents(engine)

    with pytest.raises(Exception, match="already exists"):
        command.upgrade(config, "0036")

    assert schema(engine) == old and contents(engine) == rows
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX ix_claude_calls_workspace_id_day"))
    command.upgrade(config, "0036")


def test_the_downgrade_gives_back_the_old_schema_and_rows(before):
    _, config, engine = before
    old, rows = schema(engine), contents(engine)
    command.upgrade(config, "0036")

    command.downgrade(config, "0035")

    assert schema(engine) == old and contents(engine) == rows
    command.upgrade(config, "head")


def test_the_downgrade_gives_one_row_settings_the_id_the_old_code_reads(before):
    _, config, engine = before
    command.upgrade(config, "0036")
    tables = ("drafting_settings", "reply_wait_settings", "integration_settings", "sent_offerings")
    with engine.begin() as conn:
        # Cleared and saved again on Postgres, whose sequence moves on.
        conn.execute(text("UPDATE drafting_settings SET id = 7"))
        conn.execute(
            text(f"INSERT INTO reply_wait_settings (id, seconds, changed_at) VALUES (7, 5, '{AT}')")
        )
        conn.execute(
            text(
                "INSERT INTO integration_settings (id, updated_at, updated_by)"
                f" VALUES (7, '{AT}', 'CRM')"
            )
        )
        conn.execute(
            text(f"INSERT INTO sent_offerings (id, body, sent_at) VALUES (7, '[]', '{AT}')")
        )

    command.downgrade(config, "0035")

    with engine.connect() as conn:
        ids = {t: conn.execute(text(f"SELECT id FROM {t}")).scalars().all() for t in tables}
    assert ids == dict.fromkeys(tables, [1])


def test_the_downgrade_refuses_while_another_workspace_has_rows(before):
    _, config, engine = before
    command.upgrade(config, "0036")
    with engine.begin() as conn:
        conn.execute(text("UPDATE knowledge_versions SET workspace_id = 2"))

    with pytest.raises(RuntimeError, match="knowledge_versions has rows of another workspace"):
        command.downgrade(config, "0035")

    assert "workspaces" in inspect(engine).get_table_names()


def test_every_workspace_gets_a_webhook_token_and_the_downgrade_drops_it(before):
    """0038 (BW-123): on a database with workspaces and rows that point at them."""
    _, config, engine = before
    command.upgrade(config, "0037")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO workspaces (id, slug, name, status, created_at)"
                f" VALUES (2, 'acme', 'Acme', 'suspended', '{AT}')"
            )
        )
    old, rows = schema(engine), contents(engine)

    command.upgrade(config, "0038")

    query = text("SELECT id, slug, status, webhook_token FROM workspaces ORDER BY id")
    with engine.connect() as conn:
        spaces = conn.execute(query).all()
        tokens = {token for *_, token in spaces}
    assert [s[:3] for s in spaces] == [(1, "default", "active"), (2, "acme", "suspended")]
    assert len(tokens) == 2 and all(len(token) >= 40 for token in tokens)
    assert contents(engine) == rows
    with engine.connect() as conn, pytest.raises(IntegrityError, match="UNIQUE"):
        conn.execute(text("UPDATE workspaces SET webhook_token = 'same'"))

    command.downgrade(config, "0037")

    assert schema(engine) == old and contents(engine) == rows
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM workspaces")).scalar() == 2


def test_postgres_drops_the_old_constraints_in_place():
    out = StringIO()
    config = config_for("postgresql+psycopg://user@localhost/none", out)

    command.upgrade(config, "0035:0036", sql=True)

    sql = out.getvalue()
    assert "ALTER TABLE leads DROP CONSTRAINT uq_leads_channel_external_id" in sql
    assert "ADD COLUMN workspace_id INTEGER DEFAULT '1' NOT NULL" in sql
    assert "PRIMARY KEY (workspace_id, category_id)" in sql
    assert "setval(pg_get_serial_sequence('reply_wait_settings', 'id')" in sql
    assert "PRAGMA" not in sql and "_new_" not in sql
