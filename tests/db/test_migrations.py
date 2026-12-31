"""The hand-written migrations must build exactly the schema the models describe."""

from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from wingman_leads.db.base import Base

ROOT = Path(__file__).resolve().parents[2]


def alembic_config(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url)
    return config


def test_upgrade_and_downgrade(tmp_path):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)

    command.upgrade(config, "head")
    engine = create_engine(url)
    tables = set(inspect(engine).get_table_names())
    assert {"leads", "messages", "drafts", "category_settings"} <= tables

    command.downgrade(config, "base")
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    engine.dispose()


def test_migration_matches_models(tmp_path):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    command.upgrade(alembic_config(url), "head")

    engine = create_engine(url)
    with engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        diff = compare_metadata(context, Base.metadata)
    engine.dispose()

    assert diff == []


def tables_in(db_file: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_file}")
    names = set(inspect(engine).get_table_names())
    engine.dispose()
    return names


def test_url_comes_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    target = tmp_path / "from_dotenv.db"
    (tmp_path / ".env").write_text(f"DATABASE_URL=sqlite:///{target}\n")

    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")

    assert "leads" in tables_in(target)
    assert not (tmp_path / "data").exists()


def test_exported_url_beats_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    exported = tmp_path / "exported.db"
    (tmp_path / ".env").write_text(f"DATABASE_URL=sqlite:///{tmp_path / 'from_dotenv.db'}\n")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{exported}")

    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")

    assert "leads" in tables_in(exported)
    assert not (tmp_path / "from_dotenv.db").exists()


def test_existing_chats_start_read_after_the_unread_upgrade(tmp_path):
    """0006 (BW-52) sets each chat's seen-up-to to its newest message, so nothing lights up."""
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0005")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO leads (id, channel, external_id, source, created_at)"
                " VALUES (1, 'simulator', 'a', 'live', '2026-12-21'),"
                " (2, 'simulator', 'b', 'live', '2026-12-21')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO messages (id, lead_id, channel, direction, kind, body, sender,"
                " source, created_at) VALUES"
                " (1, 1, 'simulator', 'in', 'text', 'Hi', 'lead', 'live', '2026-12-21'),"
                " (2, 1, 'simulator', 'in', 'text', 'Hi?', 'lead', 'live', '2026-12-21')"
            )
        )

    command.upgrade(config, "head")

    with engine.connect() as conn:
        seen = dict(conn.execute(text("SELECT id, owner_seen_up_to_message_id FROM leads")).all())
    engine.dispose()
    assert seen == {1: 2, 2: None}


def test_old_drafts_and_setup_runs_are_priced_after_the_spend_upgrade(tmp_path):
    """0025 (BW-85) prices old drafts from their tokens and model, leaves unknown models without
    a cost, and records old drafts and setup runs as Wingman's own spend."""
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0024")
    engine = create_engine(url)
    draft = (
        "INSERT INTO drafts (id, lead_id, status, categories, reply, citations, needs_human,"
        " needs_human_reason, check_failures, model, prompt_version, knowledge_version,"
        " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
        " covers_up_to_message_id, created_at) VALUES"
        " (:id, 1, 'sent', '[]', 'Hi', '[]', 0, '', '[]', :model, 'p1', 'k1',"
        " :read, :written, 0, 0, 1, '2026-12-20 10:00:00.000000')"
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO leads (id, channel, external_id, source, created_at)"
                " VALUES (1, 'simulator', 'a', 'live', '2026-12-20')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO messages (id, lead_id, channel, direction, kind, body, sender,"
                " source, created_at) VALUES"
                " (1, 1, 'simulator', 'in', 'text', 'Hi', 'lead', 'live', '2026-12-20')"
            )
        )
        conn.execute(
            text(draft), {"id": 1, "model": "claude-haiku-5-5", "read": 1000, "written": 200}
        )
        conn.execute(text(draft), {"id": 2, "model": "claude-mystery-1", "read": 50, "written": 5})
        conn.execute(text(draft), {"id": 3, "model": "none", "read": 0, "written": 0})
        conn.execute(
            text(
                "INSERT INTO setup_proposals (id, created_at, model, effort, prompt_version,"
                " summary, files, diffs, reasons, gaps, problems, attempts, input_tokens,"
                " output_tokens, cache_read_tokens, cache_write_tokens) VALUES"
                " (1, '2026-12-21 09:00:00.000000', 'claude-opus-5-5', 'low', 's1', '', '{}',"
                " '{}', '[]', '[]', '[]', 1, 1000, 0, 0, 0)"
            )
        )

    command.upgrade(config, "head")

    with engine.connect() as conn:
        costs = dict(conn.execute(text("SELECT id, cost_usd FROM drafts")).all())
        calls = conn.execute(
            text(
                "SELECT kind, ref_id, api_key_id, cost_usd, day FROM claude_calls"
                " ORDER BY kind, ref_id"
            )
        ).all()
    engine.dispose()
    assert costs[1] == pytest.approx((1000 * 0.10 + 200 * 0.50) / 1_000_000)
    assert costs[2] is None and costs[3] is None
    assert [(c.kind, c.ref_id, c.api_key_id, str(c.day)) for c in calls] == [
        ("draft", 1, None, "2026-12-20"),
        ("draft", 2, None, "2026-12-20"),
        ("setup", 1, None, "2026-12-21"),
    ]
    assert calls[0].cost_usd == pytest.approx(costs[1])
    assert calls[1].cost_usd is None
    assert calls[2].cost_usd == pytest.approx(4 * 1000 / 1_000_000)


def test_the_spend_upgrade_keeps_rows_that_point_at_messages(tmp_path):
    """0025 must not rebuild `messages` (SQLite refuses to drop it while a signal, conversion or
    template send points at one of its rows, with foreign keys on)."""
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0024")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO leads (id, channel, external_id, source, created_at)"
                " VALUES (1, 'simulator', 'a', 'live', '2026-12-20')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO messages (id, lead_id, channel, direction, kind, body, sender,"
                " source, created_at) VALUES"
                " (1, 1, 'simulator', 'in', 'text', 'Hi', 'lead', 'live', '2026-12-20')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO lead_signals (id, lead_id, type, strength, quote, message_id,"
                " created_at) VALUES (1, 1, 'interested', 'clear', 'Hi', 1, '2026-12-20')"
            )
        )

    command.upgrade(config, "head")

    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM lead_signals")).scalar() == 1
        assert conn.execute(text("SELECT api_key_id FROM messages")).scalar() is None
    engine.dispose()


def test_the_spend_downgrade_keeps_rows_that_point_at_drafts_and_messages(tmp_path):
    """Undoing 0025 must not rebuild `drafts` or `messages` either: an outbound message points
    at its draft, and a signal at its message."""
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO leads (id, channel, external_id, source, created_at)"
                " VALUES (1, 'simulator', 'a', 'live', '2026-12-20')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO messages (id, lead_id, channel, direction, kind, body, sender,"
                " source, created_at) VALUES"
                " (1, 1, 'simulator', 'in', 'text', 'Hi', 'lead', 'live', '2026-12-20')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO drafts (id, lead_id, status, categories, reply, citations,"
                " needs_human, needs_human_reason, check_failures, model, prompt_version,"
                " knowledge_version, input_tokens, output_tokens, cache_read_tokens,"
                " cache_write_tokens, covers_up_to_message_id, created_at) VALUES"
                " (1, 1, 'sent', '[]', 'Hello', '[]', 0, '', '[]', 'fake', 'p1', 'k1',"
                " 0, 0, 0, 0, 1, '2026-12-20')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO messages (id, lead_id, channel, direction, kind, body, sender,"
                " draft_id, source, created_at) VALUES"
                " (2, 1, 'simulator', 'out', 'text', 'Hello', 'assistant', 1, 'live',"
                " '2026-12-20')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO lead_signals (id, lead_id, type, strength, quote, message_id,"
                " created_at) VALUES (1, 1, 'interested', 'clear', 'Hi', 1, '2026-12-20')"
            )
        )

    command.downgrade(config, "0024")

    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM drafts")).scalar() == 1
        assert conn.execute(text("SELECT count(*) FROM messages")).scalar() == 2
        assert conn.execute(text("SELECT count(*) FROM lead_signals")).scalar() == 1
        columns = {c["name"] for c in inspect(conn).get_columns("messages")}
    engine.dispose()
    assert "api_key_id" not in columns


def test_drafts_already_with_meta_count_as_announced_after_0026(tmp_path):
    """0026 (BW-89) marks each draft Meta has a status for as announced, so the upgrade sends no
    `template.status_changed` about old decisions; drafts not submitted stay unmarked."""
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0025")
    engine = create_engine(url)
    insert = (
        "INSERT INTO template_drafts (id, created_at, updated_at, purpose, state, problems,"
        " history, model, revision, meta_status, meta_category) VALUES"
        " (:id, '2026-12-20', '2026-12-20', 'welcome', :state, '[]', '[]', 'm', 1, :status,"
        " :category)"
    )
    with engine.begin() as conn:
        conn.execute(text(insert), {"id": 1, "state": "draft", "status": None, "category": None})
        conn.execute(
            text(insert), {"id": 2, "state": "submitted", "status": "approved", "category": None}
        )
        conn.execute(
            text(insert),
            {"id": 3, "state": "submitted", "status": "pending", "category": "utility"},
        )

    command.upgrade(config, "head")
    with engine.connect() as conn:
        marks = dict(conn.execute(text("SELECT id, announced FROM template_drafts")).all())
    assert marks == {1: None, 2: "approved|", 3: "pending|utility"}

    command.downgrade(config, "0025")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM template_drafts")).scalar() == 3
    engine.dispose()


def test_knowledge_versions_keep_their_rows_and_take_syncs_after_0029(tmp_path):
    """0029 (BW-111) adds the commit and the `sync` way to existing knowledge versions."""
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0028")
    engine = create_engine(url)
    insert = (
        "INSERT INTO knowledge_versions (id, version, went_live_at, how, changed, files)"
        " VALUES (:id, :version, '2026-12-20', :how, '[]', '{}')"
    )
    with engine.begin() as conn:
        conn.execute(text(insert), {"id": 1, "version": "v1", "how": "start"})
        conn.execute(text(insert), {"id": 2, "version": "v2", "how": "save"})
        with pytest.raises(Exception):  # noqa: B017 - the old CHECK refuses `sync`
            with conn.begin_nested():
                conn.execute(text(insert), {"id": 9, "version": "v9", "how": "sync"})

    command.upgrade(config, "head")
    with engine.begin() as conn:
        rows = conn.execute(text('SELECT id, how, "commit" FROM knowledge_versions')).all()
        assert sorted(rows) == [(1, "start", None), (2, "save", None)]
        conn.execute(
            text(
                "INSERT INTO knowledge_versions (id, version, went_live_at, how, changed, files,"
                " \"commit\") VALUES (3, 'v3', '2026-12-21', 'sync', '[]', '{}', 'abc123')"
            )
        )

    command.downgrade(config, "0028")
    with engine.connect() as conn:
        hows = dict(conn.execute(text("SELECT id, how FROM knowledge_versions")).all())
    assert hows == {1: "start", 2: "save", 3: "reload"}
    engine.dispose()


def test_knowledge_drafts_table_comes_and_goes_with_0030(tmp_path):
    """0030 (BW-113) adds the drafts table; existing versions are untouched."""
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0029")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO knowledge_versions (id, version, went_live_at, how, changed, files)"
                " VALUES (1, 'v1', '2026-12-20', 'start', '[]', '{}')"
            )
        )

    command.upgrade(config, "head")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO knowledge_drafts (id, branch, base_commit, head_commit, files, bases,"
                " changed, version, problems, state, conflicts, created_at, updated_at) VALUES"
                " (1, 'wingman/draft', 'a1', 'b2', '{\"faqs.yaml\": \"x\"}', '{}',"
                " '[\"faqs.yaml\"]', 'v2', '[]', 'open', '[]', '2026-12-28', '2026-12-28')"
            )
        )
        with pytest.raises(Exception):  # noqa: B017 - the CHECK refuses an unknown state
            with conn.begin_nested():
                conn.execute(
                    text(
                        "INSERT INTO knowledge_drafts (id, branch, base_commit, head_commit,"
                        " files, bases, changed, problems, state, conflicts, created_at,"
                        " updated_at) VALUES (2, 'x', 'a', 'b', '{}', '{}', '[]', '[]', 'merged',"
                        " '[]', '2026-12-28', '2026-12-28')"
                    )
                )
        assert conn.execute(text("SELECT count(*) FROM knowledge_versions")).scalar() == 1

    command.downgrade(config, "0029")
    with engine.connect() as conn:
        tables = {
            r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
        }
        assert "knowledge_drafts" not in tables
        assert conn.execute(text("SELECT count(*) FROM knowledge_versions")).scalar() == 1
    engine.dispose()


def test_claude_calls_keep_their_rows_and_take_draft_tries_after_0031(tmp_path):
    """0031 (BW-114) adds the `draft_try` kind of Claude call."""
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0030")
    engine = create_engine(url)
    insert = (
        "INSERT INTO claude_calls (id, kind, model, input_tokens, output_tokens,"
        " cache_read_tokens, cache_write_tokens, at, day) VALUES"
        " (:id, :kind, 'claude-haiku-5-5', 10, 1, 0, 0, '2026-12-28', '2026-12-28')"
    )
    with engine.begin() as conn:
        conn.execute(text(insert), {"id": 1, "kind": "draft"})
        with pytest.raises(Exception):  # noqa: B017 - the old CHECK refuses `draft_try`
            with conn.begin_nested():
                conn.execute(text(insert), {"id": 9, "kind": "draft_try"})

    command.upgrade(config, "head")
    with engine.begin() as conn:
        conn.execute(text(insert), {"id": 2, "kind": "draft_try"})
        kinds = dict(conn.execute(text("SELECT id, kind FROM claude_calls")).all())
    assert kinds == {1: "draft", 2: "draft_try"}

    command.downgrade(config, "0030")
    with engine.connect() as conn:
        kinds = dict(conn.execute(text("SELECT id, kind FROM claude_calls")).all())
    assert kinds == {1: "draft", 2: "draft"}
    engine.dispose()


def test_knowledge_pulls_come_and_go_with_0032(tmp_path):
    """0032 (BW-115) adds the knowledge_pulls table; downgrade drops it."""
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO knowledge_pulls (kind, branch, title, state, created_at, updated_at)"
                " VALUES ('draft', 'wingman/draft', 'Knowledge: faqs.yaml', 'opening',"
                " '2026-12-28', '2026-12-28')"
            )
        )
        with pytest.raises(Exception):  # noqa: B017 - the CHECK refuses an unknown state
            with conn.begin_nested():
                conn.execute(
                    text(
                        "INSERT INTO knowledge_pulls (kind, branch, title, state, created_at,"
                        " updated_at) VALUES ('draft', 'b', 't', 'lost', '2026', '2026')"
                    )
                )
    command.downgrade(config, "0031")
    with engine.connect() as conn:
        tables = set(
            conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).scalars()
        )
    assert "knowledge_pulls" not in tables
    engine.dispose()


def test_template_drafts_gain_added_pull_id_with_0033(tmp_path):
    """0033 (BW-116) adds template_drafts.added_pull_id to drafts that already exist."""
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0032")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO template_drafts (created_at, updated_at, purpose, state, problems,"
                " history, model, revision) VALUES ('2026-12-28', '2026-12-28', 'thank_you',"
                " 'draft', '[]', '[]', '', 1)"
            )
        )
    command.upgrade(config, "head")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT added_pull_id FROM template_drafts")).all() == [(None,)]
    command.downgrade(config, "0032")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM template_drafts")).scalar() == 1
    engine.dispose()


def test_claude_calls_so_far_are_the_hosts_with_0039(tmp_path):
    """0039 (BW-125) says who paid for each call, the host for every one so far, and adds
    claude_accounts; downgrade keeps the calls."""
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0038")
    engine = create_engine(url)
    insert = (
        "INSERT INTO claude_calls (workspace_id, kind, model, input_tokens, output_tokens,"
        " cache_read_tokens, cache_write_tokens, at, day{0}) VALUES"
        " (1, 'draft', 'm', 1, 1, 0, 0, '2026-12-30', '2026-12-30'{1})"
    )
    with engine.begin() as conn:
        conn.execute(text(insert.format("", "")))
    command.upgrade(config, "head")
    with engine.begin() as conn:
        assert conn.execute(text("SELECT paid_by FROM claude_calls")).scalars().all() == ["host"]
        conn.execute(text(insert.format(", paid_by", ", 'own'")))
        with pytest.raises(IntegrityError):
            with conn.begin_nested():
                conn.execute(text(insert.format(", paid_by", ", 'nobody'")))
        account = "INSERT INTO claude_accounts (workspace_id, revision) VALUES (2, 0)"
        conn.execute(text(account))
        with pytest.raises(IntegrityError):  # one row a workspace
            with conn.begin_nested():
                conn.execute(text(account))
    command.downgrade(config, "0038")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM claude_calls")).scalar() == 2
        tables = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).scalars()
        assert "claude_accounts" not in set(tables)
    command.upgrade(config, "head")
    engine.dispose()
