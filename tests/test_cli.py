import shutil
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from typer.testing import CliRunner

from wingman_leads import __version__
from wingman_leads.channels.whatsapp_cloud import WhatsAppCloudChannel
from wingman_leads.cli import app
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.offerings_api import OfferingsApi, OfferingsFetchError

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Run in an empty folder with no settings, so a developer's .env is never read."""
    monkeypatch.chdir(tmp_path)
    for name in (
        "KNOWLEDGE_DIR",
        "DASHBOARD_PASSWORD",
        "SESSION_SECRET",
        "OFFERINGS_API_TOKEN",
        "OFFERINGS_SAVED_COPY",
    ):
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


def test_check_passes_with_a_note_when_the_path_sends_a_template_that_isnt_approved(
    tmp_path: Path,
):
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    text = (folder / "templates.yaml").read_text()
    (folder / "templates.yaml").write_text(text.replace("status: approved", "status: paused", 1))

    result = CliRunner().invoke(app, ["check", str(folder)])

    assert result.exit_code == 0
    lines = result.output.strip().splitlines()
    assert lines[0].startswith("OK ")
    assert lines[1].startswith("Note: path.yaml: stage 'welcome' sends template 'event_welcome'")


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
    for name in (
        "ACCESS_TOKEN",
        "PHONE_NUMBER_ID",
        "BUSINESS_ACCOUNT_ID",
        "GRAPH_VERSION",
        "APP_SECRET",
        "VERIFY_TOKEN",
    ):
        monkeypatch.delenv(f"WHATSAPP_{name}", raising=False)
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
    # Migrated first: offerings sent over the API (BW-130), kept in the database, are part of
    # the knowledge checked at start. Nothing else ran.
    assert db_file.exists()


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


def test_serve_without_whatsapp_settings_uses_the_simulator_only(serve_env):
    _, calls = serve_env

    result = CliRunner().invoke(app, ["serve"])

    assert result.exit_code == 0, result.output
    ((web_app, _),) = calls
    assert set(web_app.state.deps.core.channels) == {"simulator", "relay"}


def test_serve_with_whatsapp_settings_registers_the_cloud_channel(serve_env, monkeypatch):
    _, calls = serve_env
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "EAAG-secret")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "1065")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "app-secret-value")
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "verify-token-value")

    result = CliRunner().invoke(app, ["serve"])

    assert result.exit_code == 0, result.output
    ((web_app, _),) = calls
    channels = web_app.state.deps.core.channels
    assert set(channels) == {"simulator", "relay", "whatsapp_cloud"}
    assert isinstance(channels["whatsapp_cloud"], WhatsAppCloudChannel)
    assert "EAAG-secret" not in result.output


def test_serve_refuses_half_a_whatsapp_configuration(serve_env, monkeypatch):
    db_file, calls = serve_env
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "EAAG-secret")

    result = CliRunner().invoke(app, ["serve"])

    assert result.exit_code == 1
    assert "WhatsApp is half configured" in result.output
    assert "WHATSAPP_PHONE_NUMBER_ID" in result.output
    assert "EAAG-secret" not in result.output
    assert calls == []
    assert not db_file.exists()


def test_serve_refuses_a_stored_secret_without_its_key(serve_env, monkeypatch):
    db_file, calls = serve_env
    monkeypatch.delenv("WINGMAN_SECRETS_KEY", raising=False)
    assert CliRunner().invoke(app, ["serve"]).exit_code == 0
    engine = create_engine(f"sqlite:///{db_file}")
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO workspace_settings"
                " (workspace_id, name, value, hint, changed_at, changed_by)"
                " VALUES (2, 'relay_secret', 'gAAA', 'set', '2026-12-30 10:00:00', 'host')"
            )
        )
    engine.dispose()

    result = CliRunner().invoke(app, ["serve"])

    assert result.exit_code == 1
    assert "WINGMAN_SECRETS_KEY is not set" in result.output
    assert len(calls) == 1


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


# ---------------------------------------------------------------- offerings from an API (BW-26)

OFFERINGS_URL = "https://shop.example.com/api/offerings"
SAMPLE = (EXAMPLES / "api" / "eventco-offerings.json").read_bytes()


def api_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "api-eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    (folder / "offerings.yaml").unlink()
    with (folder / "settings.yaml").open("a") as f:
        f.write(f"offerings_url: {OFFERINGS_URL}\n")
    return folder


@pytest.fixture
def fetched(monkeypatch):
    """Replace the HTTP fetch: records (url, token) and returns `answer`, or raises it."""
    calls = []
    state = {"answer": SAMPLE}

    def fetch(self, url):
        calls.append((url, self._token))
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"]

    monkeypatch.setattr(OfferingsApi, "fetch", fetch)
    return calls, state


def test_check_fetches_offerings_from_the_url(tmp_path: Path, fetched, monkeypatch):
    calls, _ = fetched
    monkeypatch.setenv("OFFERINGS_API_TOKEN", "tok")

    result = CliRunner().invoke(app, ["check", str(api_folder(tmp_path))])

    assert result.exit_code == 0, result.output
    assert result.output.startswith("OK ")
    assert calls == [(OFFERINGS_URL, "tok")]


def test_check_fails_with_url_and_offerings_yaml(tmp_path: Path, fetched):
    folder = api_folder(tmp_path)
    shutil.copy(EXAMPLES / "eventco" / "offerings.yaml", folder / "offerings.yaml")

    result = CliRunner().invoke(app, ["check", str(folder)])

    assert result.exit_code == 1
    assert "offerings.yaml" in result.output and "offerings_url" in result.output


def test_check_reports_a_failed_fetch(tmp_path: Path, fetched):
    _, state = fetched
    state["answer"] = OfferingsFetchError("offerings API: answered HTTP 500 (expected 200)")

    result = CliRunner().invoke(app, ["check", str(api_folder(tmp_path))])

    assert result.exit_code == 1
    assert "1 problem in" in result.output
    assert "answered HTTP 500" in result.output


def test_check_reports_bad_api_offerings(tmp_path: Path, fetched):
    _, state = fetched
    state["answer"] = b'[{"id": "ev1", "name": "x", "status": "sold out"}]'

    result = CliRunner().invoke(app, ["check", str(api_folder(tmp_path))])

    assert result.exit_code == 1
    assert "offerings API: entry 1 (id 'ev1'), field 'status'" in result.output


def test_serve_refuses_with_the_api_down_and_no_saved_copy(
    serve_env, monkeypatch, tmp_path: Path, fetched
):
    _, calls = serve_env
    _, state = fetched
    state["answer"] = OfferingsFetchError("offerings API: could not be reached (ConnectError)")
    monkeypatch.setenv("KNOWLEDGE_DIR", str(api_folder(tmp_path)))
    monkeypatch.setenv("OFFERINGS_SAVED_COPY", str(tmp_path / "data" / "offerings.json"))

    result = CliRunner().invoke(app, ["serve"])

    assert result.exit_code == 1
    assert "could not be reached" in result.output and "no saved copy" in result.output
    assert calls == []


def test_serve_starts_from_the_saved_copy_with_the_api_down(
    serve_env, monkeypatch, tmp_path: Path, fetched
):
    _, calls = serve_env
    _, state = fetched
    monkeypatch.setenv("KNOWLEDGE_DIR", str(api_folder(tmp_path)))
    monkeypatch.setenv("OFFERINGS_SAVED_COPY", str(tmp_path / "data" / "offerings.json"))
    assert CliRunner().invoke(app, ["serve"]).exit_code == 0  # saves the copy
    first_version = calls[0][0].state.deps.holder.current.version
    state["answer"] = OfferingsFetchError("offerings API: could not be reached (ConnectError)")

    result = CliRunner().invoke(app, ["serve"])

    assert result.exit_code == 0, result.output
    assert calls[1][0].state.deps.holder.current.version == first_version
