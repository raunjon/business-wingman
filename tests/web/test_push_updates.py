"""Push updates (BW-55): every commit that changes something wakes the open pages' event streams,
which tell the page to ask /live; polling only runs while the stream is down."""

import asyncio
import re

import pytest
from test_webhook import deliver, payload, status_payload
from world import World, result

from wingman_leads.core.changes import ChangeFeed
from wingman_leads.core.live import Cursor
from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.db.models import Lead
from wingman_leads.web.events import StreamTiming, stream


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, whatsapp=True)
    w.login()
    yield w
    w.engine.dispose()


def _bumps(world, action) -> int:
    before = world.client.app.state.deps.changes.version
    action()
    return world.client.app.state.deps.changes.version - before


# ---------------------------------------------------------------- what wakes the streams


def test_an_inbound_whatsapp_message_wakes_the_streams(world):
    assert _bumps(world, lambda: deliver(world, payload("text"))) >= 1


def test_a_simulator_message_wakes_the_streams(world):
    send = lambda: world.client.post(  # noqa: E731
        "/simulator/send", data={"lead_name": "Asha Rao", "text": "Hi", "kind": "text"}
    )
    assert _bumps(world, send) >= 1


def test_a_draft_from_the_worker_wakes_the_streams(world):
    world.inbound("How much is the Saturday mixer?")
    assert _bumps(world, lambda: world.draft(result())) >= 1


def test_a_delivery_tick_wakes_the_streams(world):
    deliver(world, payload("text"))
    [draft_id] = world.draft(result())
    world.client.post(f"/drafts/{draft_id}/send")
    assert _bumps(world, lambda: deliver(world, status_payload("wamid.out-1", "read", 9))) >= 1


def test_an_owner_action_wakes_the_streams(world):
    lead_id = world.inbound("Hi")
    assert _bumps(world, lambda: world.client.post(f"/leads/{lead_id}/handled")) >= 1


def test_a_page_that_only_reads_wakes_nothing(world):
    world.inbound("Hi")
    assert _bumps(world, lambda: world.client.get("/")) == 0


def test_a_rolled_back_write_wakes_nothing(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'w.db'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    feed = ChangeFeed()
    feed.watch(factory)
    feed.watch(factory)  # watching twice still publishes once

    with factory() as session:
        session.add(Lead(channel="simulator", external_id="a", display_name="A"))
        session.flush()
        session.rollback()
    assert feed.version == 0

    with factory() as session:
        session.add(Lead(channel="simulator", external_id="a", display_name="A"))
        session.commit()
    assert feed.version == 1
    engine.dispose()


def test_a_publish_from_another_thread_wakes_a_waiting_stream():
    feed = ChangeFeed()

    async def main():
        waiting = asyncio.create_task(feed.wait(0, timeout=5))
        await asyncio.sleep(0.01)
        assert feed.listeners == 1
        await asyncio.to_thread(feed.publish)
        assert await asyncio.wait_for(waiting, 1) == 1
        assert feed.listeners == 0

    asyncio.run(main())


# ---------------------------------------------------------------- the stream


def _run(feed, cursors, timing, *, during=None, gone=lambda: False) -> list[str]:
    """Everything the stream sends until it ends. `cursors` is what each cursor read returns;
    `during` runs once the stream is waiting."""
    reads = iter(cursors)

    async def is_gone():
        return gone()

    async def main():
        out = []
        task = None
        async for chunk in stream(feed, lambda: next(reads), timing, is_gone):
            out.append(chunk)
            if during and task is None:
                task = asyncio.create_task(during())
        return out

    return asyncio.run(main())


A, B = Cursor(message_id=1), Cursor(message_id=2)


def test_the_stream_opens_with_a_retry_and_ends_after_its_lifetime():
    out = _run(ChangeFeed(), [A] * 10, StreamTiming(heartbeat=10, lifetime=0.05, retry_ms=1234))
    assert out[0].startswith("retry: 1234\n")
    assert not any("changed" in chunk for chunk in out)


def test_a_change_is_announced_at_once():
    feed = ChangeFeed()

    async def change():
        await asyncio.sleep(0.02)
        feed.publish()

    out = _run(feed, [A, B, B, B], StreamTiming(heartbeat=10, lifetime=0.2), during=change)
    assert out.count("event: changed\ndata: \n\n") == 1


def test_a_wake_that_moved_nothing_sends_nothing():
    feed = ChangeFeed()

    async def touch():
        await asyncio.sleep(0.02)
        feed.publish()

    out = _run(feed, [A] * 10, StreamTiming(heartbeat=10, lifetime=0.2), during=touch)
    assert out == ["retry: 2000\n: hello\n\n"]


def test_a_quiet_stream_sends_heartbeats():
    out = _run(ChangeFeed(), [A] * 50, StreamTiming(heartbeat=0.02, lifetime=0.15))
    assert out.count(": ping\n\n") >= 3


def test_a_change_made_elsewhere_shows_on_the_next_heartbeat():
    # No publish at all: another process wrote to the database.
    out = _run(ChangeFeed(), [A, B] + [B] * 50, StreamTiming(heartbeat=0.02, lifetime=0.1))
    assert out.count("event: changed\ndata: \n\n") == 1


def test_the_stream_stops_when_the_tab_has_gone():
    out = _run(ChangeFeed(), [A] * 50, StreamTiming(heartbeat=0.01, lifetime=5), gone=lambda: True)
    assert out == ["retry: 2000\n: hello\n\n"]


def test_the_events_route_streams_to_a_logged_in_owner(world):
    world.client.app.state.stream_timing = StreamTiming(heartbeat=0.02, lifetime=0.1)
    with world.client.stream("GET", "/events") as response:
        body = "".join(response.iter_text())
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    assert body.startswith("retry: ")


def test_the_events_route_needs_a_login(tmp_path):
    w = World(tmp_path)
    try:
        assert w.client.get("/events").status_code == 303
    finally:
        w.engine.dispose()


# ---------------------------------------------------------------- the page


def test_the_poller_asks_on_an_event_and_polls_only_while_the_stream_is_down(world):
    page = world.client.get("/").text
    trigger = re.search(r'<div id="live"[^>]*hx-trigger="([^"]+)"', page).group(1)
    trigger = trigger.replace("&amp;", "&")
    assert "every 5s [document.visibilityState === 'visible' && !window.wingmanPushed]" in trigger
    assert "wingman:changed[document.visibilityState === 'visible'] from:document" in trigger


def test_the_page_script_reconnects_and_catches_up(world):
    script = world.client.get("/static/desk.js").text
    assert 'new EventSource("/events")' in script
    # On every (re)connect the page asks once for whatever it missed while the stream was down.
    opened = re.search(r'addEventListener\("open", function \(\) \{(.*?)\}\);', script, re.S)
    assert "wingmanPushed = true" in opened.group(1) and "changed()" in opened.group(1)
    error = r'addEventListener\("error", function \(\) \{(.*?)\n    \}\);'
    errored = re.search(error, script, re.S)
    assert "wingmanPushed = false" in errored.group(1)
    assert "setTimeout(connect" in errored.group(1)


def test_the_page_asks_when_the_reply_window_closes_and_for_an_unread_chat_on_screen(world):
    # Neither is a database write, so no event announces it; BW-52's /live answers both when asked.
    script = world.client.get("/static/desk.js").text
    due = re.search(r"function askWhenDue\(\) \{(.*?)\n  \}", script, re.S).group(1)
    assert 'params.get("closes")' in due and "deadline = setTimeout(due" in due
    assert 'params.get("read") === "0"' in due and "wingmanViewing()" in due
    assert 'elt.id === "live") askWhenDue()' in script

    # The poller the page gets carries both.
    lead_id = world.inbound("Hi")
    page = world.client.get(f"/leads/{lead_id}").text
    url = re.search(r'<div id="live"[^>]*hx-get="([^"]+)"', page).group(1)
    assert "closes=" in url and "read=" in url


def test_a_change_announced_while_an_ask_is_out_is_asked_again_after_it(world):
    # htmx would queue it on the poller the answer replaces, and drop it with that element.
    script = world.client.get("/static/desk.js").text
    held = re.search(r"function changed\(\) \{(.*?)\n  \}", script, re.S).group(1)
    assert "if (asking)" in held and "askAgain = true" in held
    assert re.search(r'"htmx:beforeRequest".*?asking = true', script, re.S)
    after = re.search(r'"htmx:afterRequest", function \(event\) \{(.*?)\n  \}\);', script, re.S)
    assert "asking = false" in after.group(1) and "setTimeout(changed, 0)" in after.group(1)


def test_the_deadline_ask_repeats_until_the_server_agrees_the_window_closed(world):
    # A browser clock ahead of the server's gets a 204 at the deadline, and no new poller.
    script = world.client.get("/static/desk.js").text
    due = re.search(r"var due = function \(\) \{(.*?)\};", script, re.S).group(1)
    assert "changed()" in due and "setTimeout(due, RECHECK)" in due
    assert "clearTimeout(deadline)" in script
