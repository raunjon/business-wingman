"""Pages keep up without a reload: a hidden poller asks the same page every few seconds with a
version token. Nothing changed: 204, so htmx swaps nothing. Something changed: the page, from
which htmx takes the waiting list and the conversation, never the reply box the owner may be
typing in."""

import re
from html import unescape

import pytest
from world import World, result


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


def poller(page: str) -> tuple[str, str]:
    """The poller's URL and its htmx attributes."""
    match = re.search(r'<div id="live"[^>]*>', page)
    assert match, "page has no poller"
    tag = match.group(0)
    url = unescape(re.search(r'hx-get="([^"]*)"', tag).group(1))
    return url, tag


def poll(world: World, page: str):
    url, _ = poller(page)
    return world.client.get(url, headers={"HX-Request": "true"})


def fragment(page: str, element_id: str) -> str:
    start = page.index(f'id="{element_id}"')
    return unescape(page[start : start + 4000])


@pytest.fixture
def waiting(world):
    lead_id = world.inbound(body="How much is the Saturday mixer?")
    [draft_id] = world.draft(result())
    return lead_id, draft_id


def test_the_desk_polls_its_own_lead_every_few_seconds(world, waiting):
    lead_id, draft_id = waiting
    page = world.client.get(f"/leads/{lead_id}").text

    url, tag = poller(page)

    assert url.startswith(f"/leads/{lead_id}?v=")
    assert f"draft={draft_id}" in url
    assert 'hx-trigger="every 3s"' in tag
    assert 'hx-select="#live"' in tag
    assert "#waiting-list" in tag and "#conversation" in tag and "#draft-notice" in tag
    # The reply box is never swapped.
    assert "composer" not in tag and "final_text" not in tag


def test_nothing_changed_means_no_content(world, waiting):
    lead_id, _ = waiting
    page = world.client.get(f"/leads/{lead_id}").text

    response = poll(world, page)

    assert response.status_code == 204
    assert response.content == b""


def test_a_new_message_from_the_lead_shows_up(world, waiting):
    lead_id, draft_id = waiting
    page = world.client.get(f"/leads/{lead_id}").text

    world.inbound(body="Is parking included?", n=2)
    response = poll(world, page)

    assert response.status_code == 200
    assert "Is parking included?" in fragment(response.text, "conversation")
    new_url, _ = poller(response.text)
    assert new_url != poller(page)[0]
    # Still pinned to the draft the owner's reply box shows.
    assert f"draft={draft_id}" in new_url
    assert poll(world, response.text).status_code == 204


def test_the_draft_being_read_goes_out_of_date_then_a_new_one_is_offered(world, waiting):
    lead_id, draft_id = waiting
    page = world.client.get(f"/leads/{lead_id}").text

    world.inbound(body="Is parking included?", n=2)  # supersedes the draft
    stale = poll(world, page)
    notice = fragment(stale.text, "draft-notice")
    assert "out of date" in notice

    [new_draft] = world.draft(result())
    fresh = poll(world, stale.text)
    notice = fragment(fresh.text, "draft-notice")
    assert new_draft != draft_id
    assert "new draft" in notice
    assert f'href="/leads/{lead_id}"' in notice


def test_no_notice_while_the_draft_is_current(world, waiting):
    lead_id, _ = waiting
    page = world.client.get(f"/leads/{lead_id}").text

    assert "out of date" not in fragment(page, "draft-notice")
    assert "new draft" not in fragment(page, "draft-notice")


def test_the_queue_picks_up_a_new_lead(world):
    page = world.client.get("/").text
    url, _ = poller(page)
    assert url.startswith("/?v=")

    world.inbound(body="Hi, do you do weddings?", name="Ravi")
    world.draft(result())
    response = poll(world, page)

    assert response.status_code == 200
    assert "Ravi" in fragment(response.text, "waiting-list")


def test_the_queue_pins_the_lead_it_shows(world, waiting):
    """On "/" the oldest lead is open beside the list; polling keeps that lead even if the
    oldest changes, so the conversation never switches under the reply box."""
    lead_id, _ = waiting
    page = world.client.get("/").text

    url, _ = poller(page)

    assert url.startswith(f"/leads/{lead_id}?v=")


def test_the_leads_page_picks_up_a_new_chat(world):
    page = world.client.get("/leads").text
    url, tag = poller(page)
    assert url.startswith("/leads?v=")
    assert "#chat-list" in tag
    assert poll(world, page).status_code == 204

    world.inbound(body="Hello?", name="Meera")
    response = poll(world, page)

    assert response.status_code == 200
    assert "Meera" in fragment(response.text, "chat-list")


def test_polling_needs_login(tmp_path):
    w = World(tmp_path)
    try:
        for url in ("/?v=x", "/leads?v=x", "/leads/1?v=x&draft=none"):
            response = w.client.get(url)
            assert response.status_code == 303
            assert response.headers["location"] == "/login"
    finally:
        w.engine.dispose()


@pytest.mark.parametrize("path", ["/", "/leads"])
def test_the_navigation_count_keeps_up(world, path):
    page = world.client.get(path).text
    _, tag = poller(page)
    assert "#nav-waiting" in tag
    assert 'class="count"' not in fragment(page, "nav-waiting")[:200]

    world.inbound()
    world.draft(result())
    response = poll(world, page)

    assert response.status_code == 200
    assert '<span class="count">1</span>' in fragment(response.text, "nav-waiting")[:200]
