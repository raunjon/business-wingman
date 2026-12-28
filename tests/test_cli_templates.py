"""`wingman templates refresh` (BW-65): read the account's templates into templates.yaml."""

import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from wingman_leads import cli
from wingman_leads.channels.whatsapp_templates import FetchedTemplates, TemplatesFetchError
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import Template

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


def test_with_a_knowledge_repo_the_default_folder_is_not_written(folder, credentials, monkeypatch):
    """BW-111: the folder follows the repo, so the refresh is refused unless a folder is given."""
    monkeypatch.setenv("KNOWLEDGE_DIR", str(folder))
    monkeypatch.setenv("KNOWLEDGE_REPO", "acme/knowledge")
    monkeypatch.setenv("KNOWLEDGE_GITHUB_TOKEN", "github_pat_secret")
    monkeypatch.setattr(cli, "MetaTemplates", Recorder(FetchedTemplates([hello()])))
    before = (folder / "templates.yaml").read_bytes()

    refused = CliRunner().invoke(cli.app, ["templates", "refresh"])

    assert refused.exit_code == 1
    assert "knowledge comes from acme/knowledge; change it there" in refused.output
    assert (folder / "templates.yaml").read_bytes() == before

    local = CliRunner().invoke(cli.app, ["templates", "refresh", str(folder)])
    assert local.exit_code == 0, local.output
    assert "github_pat_secret" not in refused.output + local.output
