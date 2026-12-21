"""The settings page's Events panel: whether events go to the business's system, the last
delivery, and events that keep failing or died."""

from datetime import timedelta
from html import unescape

import pytest
from test_event_sender import Receiver, deliver
from world import EVENTS_SECRET, EVENTS_URL, World


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, events=True)
    w.login()
    yield w
    w.engine.dispose()


def panel(world: World) -> str:
    page = world.client.get("/settings").text
    start = page.index('id="events-heading"')
    return unescape(page[start : page.index("</section>", start)])


def test_without_events_url_the_panel_says_off(tmp_path):
    w = World(tmp_path)
    w.login()
    try:
        page = w.client.get("/settings").text
        start = page.index('id="events-heading"')
        text = unescape(page[start : page.index("</section>", start)])
        assert "Off" in text
        assert "EVENTS_URL" in text
    finally:
        w.engine.dispose()


def test_panel_shows_where_events_go_and_the_last_delivery(world):
    world.inbound()
    deliver(world, Receiver())

    text = panel(world)
    assert EVENTS_URL in text
    assert "16 Dec 10:00:00 UTC" in text
    assert EVENTS_SECRET not in text


def test_failing_and_dead_events_show(world):
    world.inbound()
    down = Receiver()
    down.status = 500
    deliver(world, down)
    assert "2 waiting" in panel(world)
    assert "HTTP 500" in panel(world)

    for _ in range(30):
        world.clock.at += timedelta(hours=1)
        deliver(world, down)

    text = panel(world)
    assert "Dead" in text
    assert "lead.created" in text

