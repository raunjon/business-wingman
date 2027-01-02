"""`wingman setup` (BW-67): runs the agent on the knowledge folder, saves the proposal in the
database and prints its reasons, gaps and diffs, without writing a knowledge file."""

import hashlib
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from wingman_leads import cli
from wingman_leads.db.base import make_engine, make_session_factory
from wingman_leads.db.models import SetupProposal
from wingman_leads.setup_agent.agent import SetupRun
from wingman_leads.setup_agent.store import save_run

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """An empty folder with only the settings the command needs, so .env is never read."""
    monkeypatch.chdir(tmp_path)
    for name in (
        "KNOWLEDGE_DIR",
        "WHATSAPP_ACCESS_TOKEN",
        "WHATSAPP_BUSINESS_ACCOUNT_ID",
        "WINGMAN_MODEL",
        "WINGMAN_EFFORT",
        "ANTHROPIC_API_KEY",
        "HOST_KEY_MONTHLY_CAP_USD",
        "KNOWLEDGE_REPO",
        "KNOWLEDGE_GITHUB_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'w.db'}")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s" * 32)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EXAMPLES / "eventco", copy)
    return copy


def _run() -> SetupRun:
    return SetupRun(
        model="claude-haiku-5-5",
        effort="medium",
        summary="EventCo closes on a call.",
        files={"path.yaml": {"before": None, "after": "ending: close\n"}},
        diffs={"path.yaml": "--- /dev/null\n+++ b/path.yaml\n@@ -0,0 +1 @@\n+ending: close\n"},
        reasons=[{"what": "path.yaml", "reason": "Bookings are confirmed on a call."}],
        gaps=[{"purpose": "thank_you", "state": "missing", "templates": []}],
        problems=[],
        attempts=1,
        input_tokens=2000,
        output_tokens=1000,
    )


def _saved(tmp_path) -> list[SetupProposal]:
    engine = make_engine(f"sqlite:///{tmp_path / 'w.db'}")
    with make_session_factory(engine)() as s:
        rows = list(s.scalars(select(SetupProposal)))
    engine.dispose()
    return rows


def test_save_run_keeps_everything_for_review(session, now):
    row = save_run(session, _run(), now=now)

    assert row.id is not None
    assert row.model == "claude-haiku-5-5"
    assert row.prompt_version == "setup-v2"
    assert row.files["path.yaml"]["after"] == "ending: close\n"
    assert row.diffs["path.yaml"].startswith("--- /dev/null")
    assert row.gaps == [{"purpose": "thank_you", "state": "missing", "templates": []}]
    assert row.cost_usd == pytest.approx((2000 * 0.10 + 1000 * 0.50) / 1_000_000)
    assert row.created_at == now


def test_setup_saves_and_prints_the_proposal_and_writes_no_file(folder, tmp_path, monkeypatch):
    seen = {}

    def fake_run(client, choice, files, offerings_json=None):
        seen["choice"] = choice
        seen["files"] = sorted(files.raw)
        return _run()

    monkeypatch.setattr(cli, "run_setup", fake_run)
    monkeypatch.setattr(cli, "_claude_client", lambda settings: SimpleNamespace())
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir()}

    result = CliRunner().invoke(cli.app, ["setup", str(folder)])

    assert result.exit_code == 0, result.output
    assert "Proposal 1" in result.output
    assert "Bookings are confirmed on a call." in result.output
    assert "thank_you: missing" in result.output
    assert "+ending: close" in result.output
    assert "Nothing was written" in result.output
    # The cheapest model and the default effort, as Settings starts with.
    assert (seen["choice"].model, seen["choice"].effort) == ("claude-haiku-5-5", "medium")
    assert "business.md" in seen["files"]
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir()}
    assert after == before
    [row] = _saved(tmp_path)
    assert row.summary == "EventCo closes on a call."


def test_setup_shows_problems_and_errors(folder, tmp_path, monkeypatch):
    failed = SetupRun(model="claude-haiku-5-5", effort="medium", error="refusal")
    monkeypatch.setattr(cli, "run_setup", lambda *a, **k: failed)
    monkeypatch.setattr(cli, "_claude_client", lambda settings: SimpleNamespace())

    result = CliRunner().invoke(cli.app, ["setup", str(folder)])

    assert result.exit_code == 1
    assert "No proposal: refusal" in result.output
    [row] = _saved(tmp_path)
    assert row.error == "refusal"


def test_setup_refreshes_templates_first_when_whatsapp_is_set(folder, monkeypatch):
    refreshed = []
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "token")
    monkeypatch.setenv("WHATSAPP_BUSINESS_ACCOUNT_ID", "123")
    monkeypatch.setattr(
        cli,
        "_refresh_templates",
        lambda ours, version, target: refreshed.append(target) or ["1 template unchanged."],
    )
    monkeypatch.setattr(cli, "run_setup", lambda *a, **k: _run())
    monkeypatch.setattr(cli, "_claude_client", lambda settings: SimpleNamespace())

    result = CliRunner().invoke(cli.app, ["setup", str(folder)])

    assert result.exit_code == 0, result.output
    assert refreshed == [folder]
    assert "1 template unchanged." in result.output


def test_setup_leaves_templates_alone_when_the_knowledge_follows_a_repo(folder, monkeypatch):
    """BW-111: the default folder follows the repo, so setup doesn't write templates.yaml."""
    refreshed = []
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "token")
    monkeypatch.setenv("WHATSAPP_BUSINESS_ACCOUNT_ID", "123")
    monkeypatch.setenv("KNOWLEDGE_DIR", str(folder))
    monkeypatch.setenv("KNOWLEDGE_REPO", "acme/knowledge")
    monkeypatch.setenv("KNOWLEDGE_GITHUB_TOKEN", "github_pat_secret")
    monkeypatch.setattr(
        cli, "_refresh_templates", lambda ours, version, target: refreshed.append(target) or []
    )
    monkeypatch.setattr(cli, "run_setup", lambda *a, **k: _run())
    monkeypatch.setattr(cli, "_claude_client", lambda settings: SimpleNamespace())

    result = CliRunner().invoke(cli.app, ["setup"])

    assert result.exit_code == 0, result.output
    assert refreshed == []
    assert "knowledge comes from acme/knowledge; change it there" in result.output


def test_setup_refuses_a_folder_that_doesnt_load(folder, monkeypatch):
    (folder / "settings.yaml").unlink()
    monkeypatch.setattr(cli, "run_setup", lambda *a, **k: pytest.fail("agent ran"))

    result = CliRunner().invoke(cli.app, ["setup", str(folder)])

    assert result.exit_code == 1
    assert "settings.yaml" in result.output


def test_setup_stops_when_the_months_budget_is_reached(folder, tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(cli, "run_setup", lambda *a, **k: asked.append(a))
    monkeypatch.setattr(cli, "_claude_client", lambda settings: SimpleNamespace())
    monkeypatch.setenv("HOST_KEY_MONTHLY_CAP_USD", "0")

    result = CliRunner().invoke(cli.app, ["setup", str(folder)])

    assert result.exit_code == 1, result.output
    assert "Claude budget for this month reached" in result.output
    assert asked == [] and _saved(tmp_path) == []
