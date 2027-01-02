"""Copying staging's database into a new preview: a consistent snapshot, never staging's file."""

import sqlite3

import pytest
from sqlalchemy import create_engine, text
from typer.testing import CliRunner

from wingman_leads.cli import app
from wingman_leads.db.copy import CopySkipped, copy_database
from wingman_leads.db.migrate import upgrade_to_head


@pytest.fixture
def staging(tmp_path):
    """A migrated database with one lead in it."""
    path = tmp_path / "staging" / "wingman.db"
    path.parent.mkdir()
    url = f"sqlite:///{path}"
    upgrade_to_head(url)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO leads (channel, external_id, display_name, source, created_at)"
                " VALUES ('whatsapp', '+911234', 'Asha', 'live', '2026-12-01 10:00:00')"
            )
        )
    engine.dispose()
    return path


def names(path):
    with sqlite3.connect(path) as connection:
        return [row[0] for row in connection.execute("SELECT display_name FROM leads")]


def test_copies_the_data_and_leaves_the_source_alone(staging, tmp_path):
    before = staging.read_bytes()
    target = tmp_path / "preview" / "wingman.db"
    target.parent.mkdir()

    revision = copy_database(staging, target)

    assert names(target) == ["Asha"]
    assert revision
    assert staging.read_bytes() == before
    assert not list(target.parent.glob("*.copying"))


def test_the_copy_is_its_own_file(staging, tmp_path):
    target = tmp_path / "wingman.db"
    copy_database(staging, target)

    with sqlite3.connect(target) as connection:
        connection.execute("UPDATE leads SET display_name = 'Changed in the preview'")

    assert names(staging) == ["Asha"]


def test_skips_when_there_is_no_source(tmp_path):
    with pytest.raises(CopySkipped, match="no database"):
        copy_database(tmp_path / "missing.db", tmp_path / "wingman.db")
    assert not (tmp_path / "wingman.db").exists()


def test_never_overwrites_a_preview_that_has_data(staging, tmp_path):
    target = tmp_path / "wingman.db"
    target.write_bytes(b"the preview's own data")

    with pytest.raises(CopySkipped, match="already has a database"):
        copy_database(staging, target)
    assert target.read_bytes() == b"the preview's own data"


def test_skips_a_schema_this_build_does_not_know(staging, tmp_path):
    # Staging is ahead: master has a migration this (older) branch doesn't.
    with sqlite3.connect(staging) as connection:
        connection.execute("UPDATE alembic_version SET version_num = 'from_the_future'")

    with pytest.raises(CopySkipped, match="from_the_future"):
        copy_database(staging, tmp_path / "wingman.db")
    assert not (tmp_path / "wingman.db").exists()


def test_skips_a_database_that_was_never_migrated(tmp_path):
    source = tmp_path / "empty.db"
    sqlite3.connect(source).close()

    with pytest.raises(CopySkipped, match="not a Wingman database"):
        copy_database(source, tmp_path / "wingman.db")


def test_the_command_says_what_happened(staging, tmp_path):
    runner = CliRunner()

    copied = runner.invoke(app, ["copy-db", str(staging), str(tmp_path / "a.db")])
    skipped = runner.invoke(app, ["copy-db", str(tmp_path / "missing.db"), str(tmp_path / "b.db")])

    assert copied.exit_code == 0 and "Copied" in copied.output
    # 3: nothing copied, for a reason the caller can live with (the preview starts empty).
    assert skipped.exit_code == 3 and "Not copied" in skipped.output


def test_the_copy_leaves_out_what_the_source_system_set_over_the_api(staging, tmp_path):
    # BW-129: staging's relay and events targets and secrets must not reach a preview.
    with sqlite3.connect(staging) as connection:
        connection.execute(
            "INSERT INTO integration_settings (id, relay_send_url, relay_secret, events_url,"
            " events_secret, updated_at, updated_by) VALUES (1, 'https://real.example/send',"
            " 'r' || hex(randomblob(20)), 'https://real.example/events',"
            " 'e' || hex(randomblob(20)), '2026-12-28 10:00:00', 'operator')"
        )
    target = tmp_path / "wingman.db"

    copy_database(staging, target)

    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT count(*) FROM integration_settings").fetchone() == (0,)
    with sqlite3.connect(staging) as connection:
        assert connection.execute("SELECT count(*) FROM integration_settings").fetchone() == (1,)
    assert names(target) == ["Asha"]


def test_the_copy_leaves_out_the_workspaces_own_settings(staging, tmp_path):
    # BW-120: their secrets, and a preview without the key they need must still start.
    with sqlite3.connect(staging) as connection:
        connection.execute(
            "INSERT INTO workspace_settings (name, value, hint, changed_at, changed_by)"
            " VALUES ('relay_secret', 'gAAA', 'set', '2026-12-30 10:00:00', 'host')"
        )
    target = tmp_path / "wingman.db"

    copy_database(staging, target)

    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT count(*) FROM workspace_settings").fetchone() == (0,)
    with sqlite3.connect(staging) as connection:
        assert connection.execute("SELECT count(*) FROM workspace_settings").fetchone() == (1,)
