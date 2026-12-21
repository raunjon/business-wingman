"""The Settings page control for how long Wingman waits before drafting."""

from datetime import timedelta
from html import unescape

import pytest
from world import START, World

from wingman_leads.core.reply_wait import MAX_SECONDS
from wingman_leads.db.models import Lead


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


def section(page: str) -> str:
    start = page.index('id="wait-heading"')
    return unescape(page[start : page.index("</section>", start)])


def due_at(world: World, lead_id: int):
    with world.factory() as session:
        return session.get(Lead, lead_id).draft_due_at


def test_shows_the_knowledge_value_by_default(world):
    html = section(world.client.get("/settings").text)

    assert 'name="seconds"' in html
    assert 'value="20"' in html
    assert "settings.yaml" in html
    assert "Use settings.yaml" not in html  # nothing to go back to


def test_saving_applies_to_the_next_message(world):
    response = world.client.post("/settings/reply-wait", data={"seconds": "60"})

    assert response.status_code == 303
    assert response.headers["location"] == "/settings?saved=wait"
    html = section(world.client.get("/settings?saved=wait").text)
    assert 'value="60"' in html
    assert "Saved" in html
    assert "Use settings.yaml (20 seconds)" in html

    lead_id = world.inbound()
    assert due_at(world, lead_id) == START + timedelta(seconds=60)


def test_an_invalid_wait_is_refused_and_nothing_changes(world):
    response = world.client.post("/settings/reply-wait", data={"seconds": "-5"})

    assert response.status_code == 400
    assert "whole number of seconds" in unescape(response.text)
    lead_id = world.inbound()
    assert due_at(world, lead_id) == START + timedelta(seconds=20)


def test_going_back_to_settings_yaml(world):
    world.client.post("/settings/reply-wait", data={"seconds": "60"})

    response = world.client.post("/settings/reply-wait/clear")

    assert response.status_code == 303
    html = section(world.client.get("/settings").text)
    assert 'value="20"' in html
    assert "Use settings.yaml" not in html
    lead_id = world.inbound()
    assert due_at(world, lead_id) == START + timedelta(seconds=20)


def test_the_input_carries_the_limits(world):
    html = section(world.client.get("/settings").text)

    assert 'min="0"' in html
    assert f'max="{MAX_SECONDS}"' in html


def test_changing_the_wait_needs_login(tmp_path):
    w = World(tmp_path)
    try:
        for path in ("/settings/reply-wait", "/settings/reply-wait/clear"):
            response = w.client.post(path, data={"seconds": "60"})
            assert response.status_code == 303
            assert response.headers["location"] == "/login"
        lead_id = w.inbound()
        assert due_at(w, lead_id) == START + timedelta(seconds=20)
    finally:
        w.engine.dispose()
