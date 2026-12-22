"""Editing the knowledge files on the dashboard (BW-58)."""

import html
import re
import shutil
from pathlib import Path

import httpx
import pytest
from world import EVENTCO, World, result

from wingman_leads.knowledge import forms
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import FILES, file_version
from wingman_leads.knowledge.offerings_api import OfferingsApi

URL = "https://shop.example.com/api/offerings"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, copy)
    return copy


@pytest.fixture
def world(tmp_path: Path, folder: Path) -> World:
    w = World(tmp_path, holder=KnowledgeHolder(folder))
    w.login()
    return w


def _textarea(page: str) -> str:
    match = re.search(r"<textarea[^>]*>\n?(.*?)</textarea>", page, re.S)
    assert match, "no editor on the page"
    return html.unescape(match.group(1))


def _save(world: World, name: str, content: str, opened: str, **kwargs):
    return world.client.post(
        "/knowledge/edit",
        data={"file": name, "content": content, "opened": opened},
        **kwargs,
    )


def test_the_editor_has_a_tab_per_file_and_the_file_as_it_is_on_disk(world, folder):
    (folder / "faqs.yaml").write_text("# edited on disk, not reloaded <yet>\n")

    page = world.client.get("/knowledge/edit?file=faqs.yaml").text

    for name in FILES:
        # The YAML files open as forms (BW-60); the text editor is a switch away.
        page_for = "form" if name in forms.SPECS else "edit"
        assert f'href="/knowledge/{page_for}?file={name}"' in page
    assert _textarea(page) == "# edited on disk, not reloaded <yet>\n"
    assert f'name="opened" value="{file_version((folder / "faqs.yaml").read_bytes())}"' in page


def test_the_editor_opens_on_the_first_file(world, folder):
    page = world.client.get("/knowledge/edit").text

    assert _textarea(page) == (folder / FILES[0]).read_text()


def test_an_unknown_file_is_not_found(world):
    assert world.client.get("/knowledge/edit?file=../.env").status_code == 404


def test_a_valid_edit_goes_live(world, folder):
    before = world.holder.current.version
    text = (folder / "faqs.yaml").read_text()
    edited = text.replace("limited street parking", "Paid parking", 1)

    response = _save(
        world, "faqs.yaml", edited, file_version(text.encode()), follow_redirects=False
    )

    assert response.status_code == 303
    assert (folder / "faqs.yaml").read_text() == edited
    version = world.holder.current.version
    assert version != before
    page = world.client.get(response.headers["location"]).text
    assert f"Saved. Version {version} is live." in page
    assert _textarea(page) == edited


def test_line_endings_from_the_browser_are_saved_as_newlines(world, folder):
    text = (folder / "faqs.yaml").read_text()
    edited = text.replace("limited street parking", "Paid parking", 1)

    _save(world, "faqs.yaml", edited.replace("\n", "\r\n"), file_version(text.encode()))

    assert (folder / "faqs.yaml").read_bytes() == edited.encode()


def test_a_broken_edit_shows_its_errors_and_keeps_the_edit(world, folder):
    live = world.holder.current
    text = (folder / "offerings.yaml").read_text()
    broken = text.replace("price: 1500", "price: fifteen hundred", 1)

    response = _save(world, "offerings.yaml", broken, file_version(text.encode()))

    assert response.status_code == 422
    assert "Not saved." in response.text
    assert "price" in response.text
    assert _textarea(response.text) == broken
    assert (folder / "offerings.yaml").read_text() == text
    assert world.holder.current is live


def test_a_save_against_a_changed_file_is_refused(world, folder):
    text = (folder / "faqs.yaml").read_text()
    (folder / "faqs.yaml").write_text(text.replace("limited", "valet", 1))
    mine = text.replace("limited", "some", 1)

    response = _save(world, "faqs.yaml", mine, file_version(text.encode()))

    assert response.status_code == 409
    assert "changed since you opened it" in response.text
    assert _textarea(response.text) == mine
    assert "valet" in (folder / "faqs.yaml").read_text()


def test_a_draft_after_a_save_records_the_new_version(world, folder):
    text = (folder / "faqs.yaml").read_text()
    _save(world, "faqs.yaml", text.replace("limited", "some", 1), file_version(text.encode()))

    world.inbound()
    (draft_id,) = world.draft(result())

    assert world.draft_row(draft_id).knowledge_version == world.holder.current.version


def test_the_knowledge_page_links_to_the_editor(world):
    # The first file, settings.yaml, opens as a form (BW-60).
    assert 'href="/knowledge/form?file=settings.yaml"' in world.client.get("/knowledge").text


def test_the_editor_needs_login(tmp_path, folder):
    w = World(tmp_path, holder=KnowledgeHolder(folder))

    assert w.client.get("/knowledge/edit").status_code == 303
    response = _save(w, "faqs.yaml", "x", "", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_offerings_from_an_api_are_read_only(tmp_path, folder):
    (folder / "offerings.yaml").unlink()
    with (folder / "settings.yaml").open("a") as f:
        f.write(f"offerings_url: {URL}\n")
    body = (EVENTCO.parent / "api" / "eventco-offerings.json").read_bytes()
    client = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))
    )
    api = OfferingsApi(client=client, saved_copy=tmp_path / "data" / "offerings.json")
    w = World(tmp_path, holder=KnowledgeHolder(folder, api))
    w.login()

    page = w.client.get("/knowledge/edit?file=offerings.yaml").text

    assert "<textarea" not in page
    assert URL in page
    assert _save(w, "offerings.yaml", "- id: ev1\n", "").status_code == 422
    assert not (folder / "offerings.yaml").exists()


def test_the_knowledge_page_lists_the_signals_and_edits_signals_yaml(world, folder):
    page = html.unescape(world.client.get("/knowledge").text)
    assert 'id="signal-asked_venue"' in page
    assert "Objection: a reason holding them back" in page
    assert "price, timing, safety, other" in page
    assert '/knowledge/edit?file=signals.yaml">Edit signals.yaml' in page

    editor = world.client.get("/knowledge/edit?file=signals.yaml").text
    assert "- id: asked_venue" in _textarea(editor)


def test_without_signals_yaml_the_page_shows_the_built_ins(world, folder):
    (folder / "signals.yaml").unlink()
    (folder / "rules.yaml").unlink()
    path = folder / "path.yaml"
    path.write_text(
        path.read_text().replace("[asked_price, asked_venue, asked_who_comes]", "[interested]")
    )
    world.holder.reload()

    page = html.unescape(world.client.get("/knowledge").text)
    assert "the built-in signals" in page
    assert 'id="signal-wants_a_call"' in page
    assert 'id="signal-asked_venue"' not in page
