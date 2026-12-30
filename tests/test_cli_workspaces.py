"""`wingman workspaces` (BW-121): the admin API's work from the command line, on a migrated
database."""

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from wingman_leads.cli import app
from wingman_leads.core import api_keys
from wingman_leads.db.base import make_engine, make_session_factory

EVENTCO = Path(__file__).resolve().parents[1] / "examples" / "eventco"


@pytest.fixture(autouse=True)
def database(monkeypatch, tmp_path):
    """An empty folder with its own database, so a developer's .env is never read."""
    monkeypatch.chdir(tmp_path)
    url = f"sqlite:///{tmp_path / 'w.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "x")
    monkeypatch.setenv("SESSION_SECRET", "x")
    return url


def run(*args: str, **kwargs):
    return CliRunner().invoke(app, ["workspaces", *args], **kwargs)


def caller(url: str, secret: str) -> api_keys.Caller | None:
    engine = make_engine(url)
    with make_session_factory(engine)() as session:
        found = api_keys.find(session, secret)
    engine.dispose()
    return found


def test_create_suspend_and_resume(database, tmp_path):
    (tmp_path / "s.json").write_text(json.dumps({"wingman_effort": "low"}))

    made = run("create", "acme", "Acme Events", "--settings", "s.json")

    assert made.exit_code == 0, made.output
    secret = made.output.strip().splitlines()[-1]
    assert secret.startswith(api_keys.SECRET_PREFIX)
    # The migration made the default one, 1.
    assert caller(database, secret).workspace_id == 2

    assert run("suspend", "acme").exit_code == 0
    assert caller(database, secret).suspended
    listed = run("list").output.splitlines()
    assert [line.split()[:2] for line in listed] == [["default", "active"], ["acme", "suspended"]]
    assert secret not in "".join(listed)

    assert run("resume", "acme").exit_code == 0
    assert not caller(database, secret).suspended


def test_what_wont_do_is_said_and_writes_nothing():
    assert run("create", "acme", "Acme").exit_code == 0

    for args, said in (
        (("create", "acme", "Acme"), "already a workspace"),
        (("create", "Not A Slug", "Acme"), "lower-case"),
        (("suspend", "nobody"), "no workspace 'nobody'"),
        (("resume", "nobody"), "no workspace 'nobody'"),
    ):
        refused = run(*args)
        assert refused.exit_code == 1 and said in refused.output, refused.output
    for given, said in (
        ("[]", "JSON object"),
        ("{", "JSON object"),
        ('{"dashboard_password": "x"}', "dashboard_password is not a workspace's setting"),
    ):
        refused = run("create", "other", "Other", "--settings", "-", input=given)
        assert refused.exit_code == 1 and said in refused.output, refused.output
    assert len(run("list").output.splitlines()) == 2


def check(*args: str):
    return CliRunner().invoke(app, ["check", *args])


def test_check_a_workspaces_folder(tmp_path):
    assert run("create", "acme", "Acme").exit_code == 0
    folder = tmp_path / "knowledge" / "workspaces" / "acme"

    missing = check("--workspace", "acme")
    assert missing.exit_code == 1 and "knowledge/workspaces/acme" in missing.output

    shutil.copytree(EVENTCO, folder)
    assert check("--workspace", "acme").output.startswith("OK ")
    (folder / "faqs.yaml").write_text("- id: [")
    broken = check("--workspace", "acme")
    assert broken.exit_code == 1 and "faqs.yaml" in broken.output

    # The default workspace's is KNOWLEDGE_DIR, as without the option.
    shutil.copytree(EVENTCO, tmp_path / "knowledge", dirs_exist_ok=True)
    assert check().output.startswith("OK ")
    assert check("--workspace", "default").output == check().output
    assert "no workspace 'nobody'" in check("--workspace", "nobody").output
    both = check(str(folder), "--workspace", "acme")
    assert both.exit_code == 1 and "not both" in both.output
