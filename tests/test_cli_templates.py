"""`wingman templates refresh` (BW-65): read the account's templates into templates.yaml."""

import shutil
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from typer.testing import CliRunner

from wingman_leads import cli
from wingman_leads.channels.whatsapp_templates import FetchedTemplates, TemplatesFetchError
from wingman_leads.core.settings_changes import Who
from wingman_leads.core.workspace_settings import WorkspaceSettings
from wingman_leads.db.base import make_engine, make_session_factory, utcnow
from wingman_leads.db.migrate import upgrade_to_head
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import Template
from wingman_leads.settings import Settings

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """An empty folder with no settings, so a developer's .env is never read."""
    monkeypatch.chdir(tmp_path)
    for name in (
        "KNOWLEDGE_DIR",
        "WHATSAPP_ACCESS_TOKEN",
        "WHATSAPP_BUSINESS_ACCOUNT_ID",
        "WHATSAPP_GRAPH_VERSION",
        "KNOWLEDGE_REPO",
        "KNOWLEDGE_GITHUB_TOKEN",
        "DASHBOARD_PASSWORD",
        "SESSION_SECRET",
        "WINGMAN_SECRETS_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EXAMPLES / "eventco", copy)
    return copy


def hello() -> Template:
    return Template.model_validate(
        {
            "name": "hello",
            "language": "en",
            "status": "approved",
            "category": "marketing",
            "body": "Hi there",
        }
    )


class Recorder:
    """Stands in for MetaTemplates: records how it was built and returns what it is given."""

    def __init__(self, fetched: FetchedTemplates | None = None, fails_with: str | None = None):
        self.fetched = fetched
        self.fails_with = fails_with
        self.built: list[tuple] = []

    def __call__(self, token, business_account_id, *, version, client):
        self.built.append((token, business_account_id, version))
        return self

    def fetch(self) -> FetchedTemplates:
        if self.fails_with:
            raise TemplatesFetchError(self.fails_with)
        return self.fetched


@pytest.fixture
def credentials(monkeypatch):
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "EAAG-secret")
    monkeypatch.setenv("WHATSAPP_BUSINESS_ACCOUNT_ID", "2001")


def test_without_credentials_it_says_what_to_set(folder):
    result = CliRunner().invoke(cli.app, ["templates", "refresh", str(folder)])

    assert result.exit_code == 1
    assert "WHATSAPP_ACCESS_TOKEN" in result.output
    assert "WHATSAPP_BUSINESS_ACCOUNT_ID" in result.output


def test_it_writes_the_merged_file_and_reports_what_changed(folder, credentials, monkeypatch):
    source = Recorder(FetchedTemplates([hello()], skipped=["odd (en)"]))
    monkeypatch.setattr(cli, "MetaTemplates", source)

    result = CliRunner().invoke(cli.app, ["templates", "refresh", str(folder)])

    assert result.exit_code == 0, result.output
    assert source.built == [("EAAG-secret", "2001", "v23.0")]
    names = [t.name for t in load_knowledge(folder).templates]
    assert "hello" in names
    assert "Added: hello (en)" in result.output
    assert "No longer on the account" in result.output
    assert "ticket_confirmation (en)" in result.output
    assert "Couldn't read: odd (en)" in result.output
    assert "Reload" in result.output
    assert "EAAG-secret" not in result.output


def test_a_failed_read_changes_nothing(folder, credentials, monkeypatch):
    before = (folder / "templates.yaml").read_bytes()
    monkeypatch.setattr(cli, "MetaTemplates", Recorder(fails_with="token"))

    result = CliRunner().invoke(cli.app, ["templates", "refresh", str(folder)])

    assert result.exit_code == 1
    assert "access token" in result.output
    assert (folder / "templates.yaml").read_bytes() == before


def test_a_broken_templates_file_is_reported_not_overwritten(folder, credentials, monkeypatch):
    (folder / "templates.yaml").write_text("- name: [broken\n")
    monkeypatch.setattr(cli, "MetaTemplates", Recorder(FetchedTemplates([hello()])))

    result = CliRunner().invoke(cli.app, ["templates", "refresh", str(folder)])

    assert result.exit_code == 1
    assert "templates.yaml:" in result.output
    assert (folder / "templates.yaml").read_text() == "- name: [broken\n"


def test_the_folder_defaults_to_knowledge_dir(folder, credentials, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_DIR", str(folder))
    monkeypatch.setattr(cli, "MetaTemplates", Recorder(FetchedTemplates([hello()])))

    result = CliRunner().invoke(cli.app, ["templates", "refresh"])

    assert result.exit_code == 0, result.output
    assert "hello" in [t.name for t in load_knowledge(folder).templates]


def fake_github(folder, monkeypatch):
    import sys

    import httpx

    sys.path.insert(0, str(Path(__file__).parent / "web"))
    from github_fake import REPO, TOKEN, GitHub

    from wingman_leads.knowledge.loader import FILES
    from wingman_leads.web import app as web_app

    github = GitHub({n: (folder / n).read_bytes() for n in FILES if (folder / n).exists()})
    real = web_app.GitHubClient
    monkeypatch.setattr(
        web_app,
        "GitHubClient",
        lambda repo, token: real(
            repo, token, client=httpx.Client(transport=httpx.MockTransport(github))
        ),
    )
    return github, REPO, TOKEN


def app_env(monkeypatch, tmp_path):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "a-long-enough-password")
    monkeypatch.setenv("SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'w.db'}")


def store(monkeypatch, tmp_path, **changes):
    """Settings kept in the database, with nothing of them in the environment."""
    app_env(monkeypatch, tmp_path)
    monkeypatch.setenv("WINGMAN_SECRETS_KEY", Fernet.generate_key().decode())
    settings = Settings(_env_file=None)
    upgrade_to_head(settings.database_url)
    engine = make_engine(settings.database_url)
    with make_session_factory(engine)() as session:
        WorkspaceSettings(settings).save(
            session, DEFAULT_WORKSPACE_ID, changes, who=Who("host"), now=utcnow()
        )
    engine.dispose()


STORED = {"whatsapp_access_token": "EAAG-stored", "whatsapp_business_account_id": "3001"}


def test_stored_credentials_and_folder_are_used(folder, monkeypatch, tmp_path):
    """BW-120: with no folder given, what is stored counts, not only .env."""
    store(monkeypatch, tmp_path, knowledge_dir=str(folder), **STORED)
    source = Recorder(FetchedTemplates([hello()]))
    monkeypatch.setattr(cli, "MetaTemplates", source)

    result = CliRunner().invoke(cli.app, ["templates", "refresh"])

    assert result.exit_code == 0, result.output
    assert source.built == [("EAAG-stored", "3001", "v23.0")]
    assert "hello" in [t.name for t in load_knowledge(folder).templates]

    # A folder given: .env only, which has no credentials.
    given = CliRunner().invoke(cli.app, ["templates", "refresh", str(folder)])
    assert given.exit_code == 1
    assert "WHATSAPP_ACCESS_TOKEN" in given.output


def test_a_stored_knowledge_repo_gets_the_pull_request(folder, monkeypatch, tmp_path):
    github, repo, token = fake_github(folder, monkeypatch)
    live = tmp_path / "live"
    store(
        monkeypatch,
        tmp_path,
        knowledge_dir=str(live),
        knowledge_repo=repo,
        knowledge_github_token=token,
        **STORED,
    )
    monkeypatch.setattr(cli, "MetaTemplates", Recorder(FetchedTemplates([hello()])))

    result = CliRunner().invoke(cli.app, ["templates", "refresh"])

    assert result.exit_code == 0, result.output
    assert f"Opened PR #101 on {repo}" in result.output
    assert b"name: hello" not in (live / "templates.yaml").read_bytes()


def test_with_a_knowledge_repo_the_refresh_opens_a_pull_request(
    folder, credentials, monkeypatch, tmp_path
):
    """BW-116: the folder follows the repo, so the refresh opens its own pull request (as the
    dashboard's does) and leaves the folder alone; with a folder given it writes that copy."""
    github, REPO, TOKEN = fake_github(folder, monkeypatch)
    live = tmp_path / "live"
    monkeypatch.setenv("KNOWLEDGE_DIR", str(live))
    monkeypatch.setenv("KNOWLEDGE_REPO", REPO)
    monkeypatch.setenv("KNOWLEDGE_GITHUB_TOKEN", TOKEN)
    app_env(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "MetaTemplates", Recorder(FetchedTemplates([hello()])))

    opened = CliRunner().invoke(cli.app, ["templates", "refresh"])

    assert opened.exit_code == 0, opened.output
    assert f"Opened PR #101 on {REPO}: https://github.com/{REPO}/pull/101" in opened.output
    head = github.pulls[101]["head"]
    assert head.startswith("wingman/templates_refresh-")
    assert b"name: hello" in github.branch_files(head)["templates.yaml"]
    assert b"name: hello" not in (live / "templates.yaml").read_bytes()

    local = CliRunner().invoke(cli.app, ["templates", "refresh", str(folder)])
    assert local.exit_code == 0, local.output
    assert b"name: hello" in (folder / "templates.yaml").read_bytes()
    assert TOKEN not in opened.output + local.output
