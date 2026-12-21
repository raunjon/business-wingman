"""The Leads page: every chat, newest activity first, driven through the web app."""

from datetime import timedelta

import pytest
from world import World, result


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


def test_requires_login(tmp_path):
    w = World(tmp_path)
    response = w.client.get("/leads")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    w.engine.dispose()


def test_empty(world):
    response = world.client.get("/leads")
    assert response.status_code == 200
    assert "No chats yet" in response.text


def test_lists_every_chat_newest_first_with_status(world):
    # Asha's draft waits; Ben's reply was sent; Cara wrote last and has no draft yet.
    asha = world.inbound("How much is the Saturday mixer?", lead="lead-1", name="Asha")
    world.draft(result())
    ben = world.inbound("Where is it?", lead="lead-2", name="Ben")
    [ben_draft] = world.draft(result(reply="At the Rooftop."))
    world.client.post(f"/drafts/{ben_draft}/send")
    world.clock.at += timedelta(minutes=1)
    cara = world.inbound("Hi there", lead="lead-3", name="Cara")

    page = world.client.get("/leads").text

    links = [page.index(f'href="/leads/{i}"') for i in (cara, ben, asha)]
    assert links == sorted(links)
    assert "Hi there" in page
    assert "You: At the Rooftop." in page
    assert "Waiting for you" in page
    assert "Not answered yet" in page
    assert "Answered" in page


def test_answered_chat_still_listed_but_not_in_the_queue(world):
    lead_id = world.inbound()
    [draft_id] = world.draft(result())
    world.client.post(f"/drafts/{draft_id}/send")

    assert f'href="/leads/{lead_id}"' not in world.client.get("/").text
    assert f'href="/leads/{lead_id}"' in world.client.get("/leads").text


def test_nav_marks_leads_current(world):
    page = world.client.get("/leads").text
    assert '<a href="/leads" class="nav-link" aria-current="page">Leads</a>' in page


def test_rows_show_priority_and_reasons(world):
    world.inbound("Is it safe to come alone?", lead="lead-1", name="Asha")
    world.draft(result(categories=["safety"], reply="Many guests come alone."))
    ben = world.inbound("Where is it?", lead="lead-2", name="Ben")
    [ben_draft] = world.draft(result(reply="At the Rooftop."))
    world.client.post(f"/drafts/{ben_draft}/send")

    page = world.client.get("/leads").text

    assert "High priority" in page
    assert "It&#39;s about a sensitive topic" in page
    ben_row = page[page.index(f'href="/leads/{ben}"') :]
    assert "Low priority" in ben_row and "Answered" in ben_row


def test_rows_show_categories_by_name(world):
    world.inbound("Is it safe, and how much?", lead="lead-1", name="Asha")
    world.draft(result(categories=["safety", "price"], reply="Many guests come alone."))
    ben = world.inbound("Hi", lead="lead-2", name="Ben")

    page = world.client.get("/leads").text

    asha_row = page[page.index("Asha") :]
    assert "Safety" in asha_row and "(sensitive)" in asha_row and "Price" in asha_row
    ben_row = page[page.index(f'href="/leads/{ben}"') :].split("</li>")[0]
    assert "Not sorted yet" in ben_row
