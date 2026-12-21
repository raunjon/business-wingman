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
    # Only the opening catch-up: nothing moved after it.
    assert sum("changed" in chunk for chunk in out) == 1


def test_a_change_is_announced_at_once():
    feed = ChangeFeed()

    async def change():
        await asyncio.sleep(0.02)
        feed.publish()

    out = _run(feed, [A, B, B, B], StreamTiming(heartbeat=10, lifetime=0.2), during=change)
    assert out[1:].count("event: changed\ndata: \n\n") == 1


def test_a_wake_that_moved_nothing_sends_nothing():
    feed = ChangeFeed()

    async def touch():
        await asyncio.sleep(0.02)
        feed.publish()

    out = _run(feed, [A] * 10, StreamTiming(heartbeat=10, lifetime=0.2), during=touch)
    assert out == ["retry: 2000\nevent: changed\ndata: \n\n"]


def test_a_quiet_stream_sends_heartbeats():
    out = _run(ChangeFeed(), [A] * 50, StreamTiming(heartbeat=0.02, lifetime=0.15))
    assert out.count(": ping\n\n") >= 3


def test_a_change_made_elsewhere_shows_on_the_next_heartbeat():
    # No publish at all: another process wrote to the database.
    out = _run(ChangeFeed(), [A, B] + [B] * 50, StreamTiming(heartbeat=0.02, lifetime=0.1))
    assert out[1:].count("event: changed\ndata: \n\n") == 1


def test_the_stream_opens_by_announcing_a_change_after_reading_its_cursor():
    """Codex on #65: the browser's `open` comes with the headers, before the stream has read
    the cursor it compares against. A /live asked then could read an older cursor than the
    stream's, and a write in between would never be announced. So the stream itself says
    "changed" first, once its cursor is read: the page's ask reads at least that cursor."""
    reads = []

    def read():
        reads.append(A)
        return A

    async def main():
        chunks = stream(ChangeFeed(), read, StreamTiming(heartbeat=10, lifetime=0.05), _never)
        first = await anext(chunks)
        assert reads == [A]  # read before anything is sent
        await chunks.aclose()
        return first

    assert asyncio.run(main()) == "retry: 2000\nevent: changed\ndata: \n\n"


async def _never():
    return False


def test_the_stream_stops_when_the_tab_has_gone():
    out = _run(ChangeFeed(), [A] * 50, StreamTiming(heartbeat=0.01, lifetime=5), gone=lambda: True)
    assert out == ["retry: 2000\nevent: changed\ndata: \n\n"]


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
    # The stream's own first event asks for what was missed (once its cursor is read); asking
    # on `open` too could read an older cursor than the stream's.
    assert "wingmanPushed = true" in opened.group(1) and "changed()" not in opened.group(1)
    error = r'addEventListener\("error", function \(\) \{(.*?)\n    \}\);'
    errored = re.search(error, script, re.S)
    assert "wingmanPushed = false" in errored.group(1)
    assert "setTimeout(connect" in errored.group(1)


def test_the_page_asks_when_the_reply_window_closes_and_for_an_unread_chat_on_screen(world):
    # Neither is a database write, so no event announces it; BW-52's /live answers both when asked.
    script = world.client.get("/static/desk.js").text
    due = re.search(r"function askWhenDue\(\) \{(.*?)\n  \}", script, re.S).group(1)
    assert 'params.get("closes")' in due and "deadline = setTimeout(due" in due
    assert "unreadOnScreen()" in due
    check = re.search(r"function unreadOnScreen\(\) \{(.*?)\n  \}", script, re.S).group(1)
    assert 'get("read") === "0"' in check and "wingmanViewing()" in check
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
    assert "askAgain = true" in held
    # Held only while the ask can still land: its poller is on the page and it hasn't ended.
    assert "poller.isConnected" in held and "readyState" in held


def test_an_ask_ends_by_the_request_itself_not_by_htmx_events(world):
    """Codex on #65 (twice): htmx 2.0.4 doesn't reliably report the end of a request whose
    poller was replaced (by its own answer, or by a boosted page while it was out). Waiting on
    its events left the ask "out" forever and froze the page. The request's own `loadend` always
    fires, and an ask whose poller left the page is lost: it is asked again from the new page."""
    script = world.client.get("/static/desk.js").text
    assert '"htmx:afterRequest"' not in script
    begun = re.search(r'"htmx:beforeRequest", function \(event\) \{(.*?)\n  \}\);', script, re.S)
    body = begun.group(1)
    assert 'addEventListener("loadend"' in body
    assert 'addEventListener("readystatechange"' in body and "lost = true" in body
    ended = re.search(r'addEventListener\("loadend", function \(\) \{(.*?)\n    \}\);', body, re.S)
    end = ended.group(1)
    assert "setTimeout(changed, RECHECK)" in end  # failed: ask again shortly
    assert "askAgain || mine.lost" in end and "setTimeout(changed, settleDelay())" in end


def test_the_deadline_ask_repeats_until_the_server_agrees_the_window_closed(world):
    # A browser clock ahead of the server's gets a 204 at the deadline, and no new poller.
    script = world.client.get("/static/desk.js").text
    due = re.search(r"var due = function \(\) \{(.*?)\};", script, re.S).group(1)
    assert "changed()" in due and "setTimeout(due, RECHECK)" in due
    assert "clearTimeout(deadline)" in script


def test_the_page_asks_when_a_resize_shows_an_unread_chat(world):
    """Codex on #65: `/` below the breakpoint shows the list; widening the window (or turning
    a tablet) shows the chat, with no visibility change and, while pushed, no poll."""
    script = world.client.get("/static/desk.js").text
    resized = re.search(r'addEventListener\("resize", function \(\) \{(.*?)\n  \}\);', script, re.S)
    assert resized, "no resize listener"
    assert "unreadOnScreen()" in resized.group(1)
    check = re.search(r"function unreadOnScreen\(\) \{(.*?)\n  \}", script, re.S).group(1)
    assert 'get("read") === "0"' in check and "wingmanViewing()" in check


def test_the_page_asks_when_back_restores_a_cached_page(world):
    """Codex on #65: Back after a boosted link restores the page from htmx's history cache,
    with its old poller and cursor. The stream has already announced what changed since, and
    while it is up nothing polls: ask once the restored poller is in place."""
    script = world.client.get("/static/desk.js").text
    restored = re.search(
        r'addEventListener\("htmx:historyRestore", function \(\) \{(.*?)\n  \}\);', script, re.S
    )
    assert restored, "no historyRestore listener"
    assert "changed()" in restored.group(1)


def test_a_failed_ask_is_asked_again(world):
    """Codex on #65: a /live that fails (a network error, a 5xx) while the stream stays up is
    never announced again, and nothing polls. The page asks again a few seconds later."""
    script = world.client.get("/static/desk.js").text
    ended = re.search(
        r'addEventListener\("loadend", function \(\) \{(.*?)\n    \}\);', script, re.S
    )
    assert "xhr.status >= 200 && xhr.status < 300" in ended.group(1)
    assert "setTimeout(changed, RECHECK)" in ended.group(1)


def test_the_page_asks_after_a_boosted_navigation(world):
    """Codex on #65: a write announced while a boosted link's page is loading is asked for on
    the old page; the new page then arrives with an older cursor, and nothing asks again."""
    script = world.client.get("/static/desk.js").text
    handlers = re.findall(r'"htmx:afterSettle", function \(event\) \{(.*?)\n  \}\);', script, re.S)
    assert any("detail.boosted" in h and "changed()" in h for h in handlers)


def test_a_held_change_is_replayed_after_the_new_poller_is_wired_up(world):
    """Codex on #65: htmx wires up a swapped-in poller in its settle step (20 ms later), so a
    held change replayed at once reached no listener and was lost."""
    script = world.client.get("/static/desk.js").text
    delay = re.search(r"function settleDelay\(\) \{(.*?)\n  \}", script, re.S).group(1)
    assert "defaultSettleDelay" in delay


def test_a_change_that_started_no_ask_is_dispatched_again(world):
    """Whatever the next timing gap turns out to be: a change dispatched while the page is in
    view must start an ask. If none has started a moment later, dispatch it again."""
    script = world.client.get("/static/desk.js").text
    held = re.search(r"function changed\(\) \{(.*?)\n  \}", script, re.S).group(1)
    assert "watchdog = setTimeout(" in held and "if (started === before) changed();" in held
    # Counted, not cleared: the ask usually starts while the event is being dispatched, before
    # the watchdog is set, so clearing it from the ask loops once a second (seen in a browser).
    begun = re.search(r'"htmx:beforeRequest", function \(event\) \{(.*?)\n  \}\);', script, re.S)
    assert "started += 1" in begun.group(1)


def test_no_name_in_the_page_script_is_both_a_variable_and_a_function(world):
    # A `var` of the same name in the same scope silently replaces a function once it's
    # assigned ("settled is not a function", caught in a browser, not by these text checks).
    script = world.client.get("/static/desk.js").text
    # Each feature is its own top-level `(function () { ... })();`, its own scope.
    for block in script.split("\n(function () {")[1:]:
        functions = set(re.findall(r"\bfunction (\w+)\(", block))
        variables = set(re.findall(r"\bvar (\w+)\b", block))
        assert not functions & variables
