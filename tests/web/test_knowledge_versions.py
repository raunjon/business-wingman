"""Knowledge versions on the dashboard (BW-59): the list, one version against the live one, and
restoring it."""

import html
import re
import shutil
from pathlib import Path

import pytest
from world import EVENTCO, World

from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import file_version
from wingman_leads.knowledge.versions import VersionLog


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


@pytest.fixture
def log(world: World) -> VersionLog:
    return VersionLog(world.factory)


def _save_faq(world: World, folder: Path) -> str:
    content = (folder / "faqs.yaml").read_text()
    edited = content.replace("limited street parking", "Paid parking", 1)
    response = world.client.post(
        "/knowledge/edit",
        data={"file": "faqs.yaml", "content": edited, "opened": file_version(content.encode())},
        follow_redirects=False,
    )
    assert response.status_code == 303
    return world.holder.current.version


def _text(page: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", page))


def test_the_knowledge_page_links_to_the_versions(world):
    assert 'href="/knowledge/versions"' in world.client.get("/knowledge").text


def test_the_list_shows_each_version_newest_first(world, folder, log):
    started = world.holder.current.version
    saved = _save_faq(world, folder)

    page = world.client.get("/knowledge/versions").text

    assert page.index(saved) < page.index(started)
    rows = log.recent()
    assert f'href="/knowledge/versions/{rows[0].id}"' in page
    assert "Editor save" in page and "faqs.yaml" in page
    assert "Start" in page
    # The live one is marked.
    assert "Live" in page


def test_a_draft_s_knowledge_version_can_be_looked_up(world, folder, log):
    started = world.holder.current.version
    _save_faq(world, folder)

    page = world.client.get(f"/knowledge/versions?version={started}").text

    assert f'href="/knowledge/versions/{log.recent()[1].id}"' in page
    assert f'href="/knowledge/versions/{log.recent()[0].id}"' not in page

    missing = world.client.get("/knowledge/versions?version=nope0000").text
    assert "No kept version has the id" in _text(missing)


def test_a_version_shows_its_files_and_what_restoring_it_would_change(world, folder, log):
    _save_faq(world, folder)
    first = log.recent()[1]

    page = world.client.get(f"/knowledge/versions/{first.id}").text
    text = _text(page)

    assert first.version in page
    # Against the live version: the save's line goes, the old one comes back.
    assert re.search(r'class="diff-del"[^>]*>[^<]*Paid parking', page)
    assert re.search(r'class="diff-add"[^>]*>[^<]*limited street parking', page)
    assert "Same as live" in text  # the other files
    assert f'action="/knowledge/versions/{first.id}/restore"' in page


def test_the_live_version_has_nothing_to_restore(world, log):
    page = world.client.get(f"/knowledge/versions/{log.recent()[0].id}").text

    assert "/restore" not in page
    assert "This is the live version" in _text(page)


def test_restore_goes_live_and_adds_a_version(world, folder, log):
    started = world.holder.current.version
    _save_faq(world, folder)
    first = log.recent()[1]

    response = world.client.post(f"/knowledge/versions/{first.id}/restore", follow_redirects=False)

    assert response.status_code == 303
    assert world.holder.current.version == started
    assert "limited street parking" in (folder / "faqs.yaml").read_text()
    newest = log.recent()[0]
    assert (newest.how, newest.version) == ("restore", started)
    page = world.client.get(response.headers["location"]).text
    assert f"Restored. Version {started} is live." in _text(page)


def test_a_restore_that_fails_the_check_shows_why_and_changes_nothing(world, folder, log):
    broken = dict(log.recent()[0].files)
    broken["offerings.yaml"] = broken["offerings.yaml"].replace("price: 1500", "price: lots", 1)
    bad = log.record("save", {n: t.encode() for n, t in broken.items()}, "brokenvers")
    # Put the live files back as the newest kept version, so `bad` is an older one.
    log.record("reload", world.holder.live_files, world.holder.current.version)
    live = world.holder.current

    response = world.client.post(f"/knowledge/versions/{bad.id}/restore")

    assert response.status_code == 422
    assert world.holder.current is live
    text = _text(response.text)
    assert "Not restored" in text and "price" in text
    assert log.recent()[0].how == "reload"


def test_an_unknown_version_is_not_found(world):
    assert world.client.get("/knowledge/versions/999").status_code == 404
    assert world.client.post("/knowledge/versions/999/restore").status_code == 404


def test_versions_need_a_login(tmp_path, folder):
    w = World(tmp_path, holder=KnowledgeHolder(folder))
    response = w.client.get("/knowledge/versions", follow_redirects=False)
    assert response.status_code in (302, 303, 307)


def test_only_the_newest_copy_of_the_live_files_is_marked_live(world, folder, log):
    _save_faq(world, folder)
    first = log.recent()[1]
    world.client.post(f"/knowledge/versions/{first.id}/restore")

    page = world.client.get("/knowledge/versions").text

    assert page.count("version-live") == 1
    newest = log.recent()[0]
    assert page.index("version-live") < page.index(f"/knowledge/versions/{newest.id}")


def test_a_restore_preview_keeps_content_lines_that_start_with_dashes_or_pluses():
    # BW-61: only the two generated header lines go; a file line such as "-- No refunds"
    # is a real change and the preview must show it.
    from wingman_leads.web.knowledge_page import _diffs

    live = {"faqs.yaml": "intro\n-- No refunds after booking.\nend\n"}
    kept = {"faqs.yaml": "intro\n++ Free cancellation.\nend\n"}

    [diff] = [d for d in _diffs(live, kept) if d.lines]
    lines = [line for _, line in diff.lines]

    assert ("diff-del", "--- No refunds after booking.") in diff.lines
    assert ("diff-add", "+++ Free cancellation.") in diff.lines
    assert not any(line.startswith(("--- live", "+++ this version")) for line in lines)
