import shutil
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect
from typer.testing import CliRunner

from wingman_leads import __version__
from wingman_leads.cli import app
from wingman_leads.knowledge.loader import load_knowledge

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Run in an empty folder with no settings, so a developer's .env is never read."""
    monkeypatch.chdir(tmp_path)
    for name in ("KNOWLEDGE_DIR", "DASHBOARD_PASSWORD", "SESSION_SECRET"):
        monkeypatch.delenv(name, raising=False)


def test_version_command_prints_version():
    result = CliRunner().invoke(app, ["version"])

    assert result.exit_code == 0
    assert __version__ in result.output


def test_check_ok():
    folder = EXAMPLES / "eventco"

    result = CliRunner().invoke(app, ["check", str(folder)])

    assert result.exit_code == 0
    assert result.output.strip() == f"OK {load_knowledge(folder).version}"


def test_check_fails_on_check_problem(tmp_path: Path):
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    with (folder / "categories.yaml").open("a") as f:
        f.write("- id: other\n  description: Anything else.\n")

    result = CliRunner().invoke(app, ["check", str(folder)])

    assert result.exit_code == 1
    assert "OK" not in result.output
    assert "other" in result.output and "reserved" in result.output


def test_check_fails_on_load_problems(tmp_path: Path):
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    (folder / "faqs.yaml").unlink()
    with (folder / "categories.yaml").open("a") as f:
        f.write("- id: price\n  description: Again.\n")

    result = CliRunner().invoke(app, ["check", str(folder)])

    assert result.exit_code == 1
    assert "2 problems" in result.output
    assert "faqs.yaml" in result.output and "categories.yaml" in result.output


def test_check_defaults_to_knowledge_dir(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_DIR", str(EXAMPLES / "shopco"))

    result = CliRunner().invoke(app, ["check"])

    assert result.exit_code == 0
    assert result.output.startswith("OK ")


def test_check_default_reads_dot_env(tmp_path: Path):
    (tmp_path / ".env").write_text(f"KNOWLEDGE_DIR={EXAMPLES / 'shopco'}\n")

    result = CliRunner().invoke(app, ["check"])

    assert result.exit_code == 0


def test_check_missing_folder():
    result = CliRunner().invoke(app, ["check", "no-such-folder"])

    assert result.exit_code == 1
    assert "no-such-folder" in result.output and "not a folder" in result.output


@pytest.fixture
def serve_env(monkeypatch, tmp_path: Path):
    """Everything `wingman serve` needs, on a SQLite file; uvicorn is replaced by a recorder."""
    db_file = tmp_path / "data" / "wingman.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("KNOWLEDGE_DIR", str(EXAMPLES / "eventco"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "secret")
    monkeypatch.setenv("DRAFTER", "fake")
    calls = []
    monkeypatch.setattr(
        "wingman_leads.cli.uvicorn.run",
        lambda app, **kwargs: calls.append((app, kwargs)),
    )
    return db_file, calls


def test_serve_migrates_and_starts_the_app(serve_env):
    db_file, calls = serve_env

    result = CliRunner().invoke(app, ["serve", "--port", "8123"])

    assert result.exit_code == 0, result.output
    assert {"leads", "messages", "drafts", "category_settings"} <= tables(db_file)
    ((web_app, kwargs),) = calls
    assert kwargs["host"] == "0.0.0.0" and kwargs["port"] == 8123
    assert web_app.state.deps.holder.current.version == load_knowledge(EXAMPLES / "eventco").version


def test_serve_refuses_broken_knowledge(serve_env, monkeypatch, tmp_path: Path):
    db_file, calls = serve_env
    folder = tmp_path / "broken"
    shutil.copytree(EXAMPLES / "eventco", folder)
    (folder / "faqs.yaml").unlink()
    monkeypatch.setenv("KNOWLEDGE_DIR", str(folder))

    result = CliRunner().invoke(app, ["serve"])

    assert result.exit_code == 1
    assert "faqs.yaml" in result.output
    assert calls == []
    assert not db_file.exists()  # nothing migrated either


def test_serve_refuses_missing_knowledge_folder(serve_env, monkeypatch, tmp_path: Path):
    _, calls = serve_env
    monkeypatch.setenv("KNOWLEDGE_DIR", str(tmp_path / "nowhere"))

    result = CliRunner().invoke(app, ["serve"])

    assert result.exit_code == 1
    assert "not a folder" in result.output
    assert calls == []


def test_serve_refuses_missing_settings(serve_env, monkeypatch):
    _, calls = serve_env
    monkeypatch.delenv("DASHBOARD_PASSWORD")

    result = CliRunner().invoke(app, ["serve"])

    assert result.exit_code == 1
    assert "DASHBOARD_PASSWORD" in result.output
    assert calls == []


def tables(db_file: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_file}")
    names = set(inspect(engine).get_table_names())
    engine.dispose()
    return names


def test_serve_keeps_http_request_urls_out_of_the_logs(serve_env, monkeypatch):
    # httpx logs every request URL at INFO, and the ntfy URL carries the secret topic.
    import logging

    for name in ("httpx", "httpcore", "wingman_leads"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.NOTSET)
    monkeypatch.setattr(logging.getLogger(), "level", logging.WARNING)

    result = CliRunner().invoke(app, ["serve"])

    assert result.exit_code == 0, result.output
    assert logging.getLogger("wingman_leads.core.worker").isEnabledFor(logging.INFO)
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
