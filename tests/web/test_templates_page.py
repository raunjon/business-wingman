"""The Templates page (BW-65): the account's templates as Wingman knows them, and a Refresh button
that reads them from WhatsApp."""

import shutil
from html import unescape
from pathlib import Path

import pytest
from world import EVENTCO, World

from wingman_leads.channels.whatsapp_templates import FetchedTemplates, TemplatesFetchError
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.models import Template


class FakeSource:
    def __init__(self, *templates: Template, skipped=(), fails_with: str | None = None):
        self.templates = list(templates)
        self.skipped = list(skipped)
        self.fails_with = fails_with
        self.calls = 0

    def fetch(self) -> FetchedTemplates:
        self.calls += 1
        if self.fails_with is not None:
            raise TemplatesFetchError(self.fails_with)
        return FetchedTemplates(self.templates, self.skipped)


def hello(**fields) -> Template:
    data = {
        "name": "hello",
        "language": "en",
        "status": "approved",
        "category": "marketing",
        "body": "Hi <there>",
    }
    data.update(fields)
    return Template.model_validate(data)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, copy)
    return copy


def make_world(tmp_path, folder, source=None) -> World:
    w = World(tmp_path, holder=KnowledgeHolder(folder), templates_source=source)
    w.login()
    return w


def page(world: World) -> str:
    response = world.client.get("/knowledge/templates")
    assert response.status_code == 200
    return unescape(response.text)


def test_lists_each_template_with_its_status_category_purpose_and_text(tmp_path, folder):
    html = page(make_world(tmp_path, folder, FakeSource()))

    for text in (
        "ticket_confirmation",
        "Your ticket for {{1}}",
        "You're in, {{1}}!",
        "View ticket",
        "Utility",
        "Approved",
        "Confirmation",
        "event_reminder",
        "Pending",
        "No purpose yet",
        "lead.name",
    ):
        assert text in html, text


def test_without_a_templates_file_it_says_how_to_get_one(tmp_path, folder):
    (folder / "templates.yaml").unlink()
    (folder / "path.yaml").unlink()

    html = page(make_world(tmp_path, folder, FakeSource()))

    assert "No templates yet" in html


def test_without_credentials_there_is_no_refresh_button_and_it_says_what_to_set(tmp_path, folder):
    html = page(make_world(tmp_path, folder, None))

    assert "Refresh from WhatsApp" not in html
    assert "WHATSAPP_ACCESS_TOKEN" in html
    assert "WHATSAPP_BUSINESS_ACCOUNT_ID" in html
    assert "/knowledge/edit?file=templates.yaml" in html


def test_refresh_without_credentials_is_a_clear_message_not_an_error_page(tmp_path, folder):
    world = make_world(tmp_path, folder, None)

    response = world.client.post("/knowledge/templates/refresh")

    assert response.status_code == 409
    assert "WHATSAPP_BUSINESS_ACCOUNT_ID" in unescape(response.text)


def test_refresh_reads_merges_saves_and_reports(tmp_path, folder):
    source = FakeSource(hello(), skipped=["odd (en)"])
    world = make_world(tmp_path, folder, source)
    before = world.holder.current.version

    response = world.client.post("/knowledge/templates/refresh")

    assert response.status_code == 200
    html = unescape(response.text)
    assert source.calls == 1
    assert world.holder.current.version != before
    assert f"Version {world.holder.current.version} is live" in html
    assert "Added: hello (en)" in html
    assert "No longer on the account" in html
    assert "Couldn't read: odd (en)" in html
    # The new template is listed, with its text escaped.
    assert "hello" in html
    assert "Hi &lt;there&gt;" in response.text
    # Kept as a version like any edit.
    assert "templates.yaml" in world.client.get("/knowledge/versions").text


def test_a_failed_read_is_shown_and_nothing_changes(tmp_path, folder):
    world = make_world(tmp_path, folder, FakeSource(fails_with="refused"))
    before = (folder / "templates.yaml").read_bytes()
    version = world.holder.current.version

    response = world.client.post("/knowledge/templates/refresh")

    assert response.status_code == 502
    assert "WHATSAPP_BUSINESS_ACCOUNT_ID" in unescape(response.text)
    assert (folder / "templates.yaml").read_bytes() == before
    assert world.holder.current.version == version


def test_the_knowledge_page_links_to_the_templates(tmp_path, folder):
    world = make_world(tmp_path, folder, FakeSource())

    assert 'href="/knowledge/templates"' in world.client.get("/knowledge").text


def test_needs_a_login(tmp_path, folder):
    world = World(tmp_path, holder=KnowledgeHolder(folder), templates_source=FakeSource())

    assert world.client.get("/knowledge/templates").status_code == 303
    assert world.client.post("/knowledge/templates/refresh").status_code == 303
