"""Live updates and unread (BW-52): the Desk keeps up by itself, without a reload."""

import re
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import event, select
from world import World, result

from wingman_leads.db.models import Draft, Lead, Message


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


def _poller(page: str) -> dict[str, str]:
    """The query the page's poller sends next, as a dict."""
    url = re.search(r'<div id="live"[^>]*hx-get="([^"]+)"', page).group(1)
    return {k: v[0] for k, v in parse_qs(urlparse(url.replace("&amp;", "&")).query).items()}


def _poll(world, params: dict[str, str], **extra):
    return world.client.get("/live", params={**params, **extra})


def _appended(text: str) -> str:
    """What a poll adds to the end of the conversation."""
    m = re.search(r'<ol hx-swap-oob="beforeend:#thread">(.*?)</ol>', text, re.S)
    return m.group(1) if m else ""


def _seen(world, lead_id):
    with world.factory() as session:
        return session.get(Lead, lead_id).owner_seen_up_to_message_id


# ---------------------------------------------------------------- the cursor


def test_a_poll_with_nothing_new_is_a_204(world):
    lead_id = world.inbound("Hi")
    page = world.client.get(f"/leads/{lead_id}").text

    response = _poll(world, _poller(page))

    assert response.status_code == 204
    assert response.text == ""


def test_a_poll_returns_only_the_messages_after_the_cursor(world):
    lead_id = world.inbound("First question", n=1)
    page = world.client.get(f"/leads/{lead_id}").text
    world.clock.at += timedelta(minutes=1)
    world.inbound("Second question", n=2)

    response = _poll(world, _poller(page))

    assert response.status_code == 200
    appended = _appended(response.text)
    assert "Second question" in appended
    assert "First question" not in appended
    # The next poll starts from the new cursor: nothing more to say.
    assert _poll(world, _poller(response.text)).status_code == 204


def test_a_new_draft_replaces_an_untouched_reply_box(world):
    lead_id = world.inbound("How much?")
    page = world.client.get(f"/leads/{lead_id}").text
    assert _poller(page)["draft"] == "none"
    [draft_id] = world.draft(result(reply="It's ₹1500."))

    response = _poll(world, _poller(page), typed="0")

    assert re.search(r'id="reply-area"[^>]*hx-swap-oob="true"', response.text)
    assert re.search(r'id="suggestion"[^>]*hx-swap-oob="true"', response.text)
    assert "Suggested by Wingman" in response.text
    assert f'action="/drafts/{draft_id}/send"' in response.text
    assert re.search(r'id="chat-info"[^>]*hx-swap-oob="true"', response.text)
    assert _poller(response.text)["draft"] == str(draft_id)


def test_a_superseded_draft_never_touches_what_the_owner_is_typing(world):
    lead_id = world.inbound("How much?", n=1)
    [draft_id] = world.draft(result())
    page = world.client.get(f"/leads/{lead_id}").text
    assert _poller(page)["draft"] == str(draft_id)
    world.clock.at += timedelta(minutes=1)
    world.inbound("And is there parking?", n=2)  # supersedes the draft being edited

    response = _poll(world, _poller(page), typed="1")

    assert "<textarea" not in response.text
    assert 'id="reply-area"' not in response.text
    assert 'id="reply-notice" hx-swap-oob="true"' in response.text
    assert "Your text is kept" in response.text
    # The poller stays on the draft the box was made for, so the notice stays too.
    assert _poller(response.text)["draft"] == str(draft_id)
    assert "And is there parking?" in _appended(response.text)


def test_delivery_ticks_change_without_new_messages(world):
    lead_id = world.inbound()
    [draft_id] = world.draft(result())
    world.client.post(f"/drafts/{draft_id}/send")
    page = world.client.get(f"/leads/{lead_id}").text
    [out] = world.outbound()
    with world.factory() as session:
        m = session.get(Message, out.id)
        m.delivery_status, m.delivery_status_at = "read", world.clock() + timedelta(seconds=5)
        session.commit()

    response = _poll(world, _poller(page))

    assert response.status_code == 200
    assert f'id="meta-{out.id}" hx-swap-oob="true"' in response.text
    assert 'aria-label="Read"' in response.text


@pytest.mark.parametrize("late", [timedelta(0), timedelta(hours=-1)])
def test_a_tick_is_seen_even_when_its_report_is_late_or_shares_a_time(world, late):
    """Codex on #62: the report's own time can be older than, or equal to, one already stored."""
    lead_id = world.inbound()
    [draft_id] = world.draft(result())
    world.client.post(f"/drafts/{draft_id}/send")
    [out] = world.outbound()
    at = world.clock()
    with world.factory() as session:
        m = session.get(Message, out.id)
        m.delivery_status, m.delivery_status_at = "delivered", at
        session.commit()
    page = world.client.get(f"/leads/{lead_id}").text
    with world.factory() as session:
        m = session.get(Message, out.id)
        m.delivery_status, m.delivery_status_at = "read", at + late
        session.commit()

    response = _poll(world, _poller(page))

    assert response.status_code == 200
    meta = re.search(
        rf'<span class="meta" id="meta-{out.id}" hx-swap-oob="true">.*?</span>\s*</span>',
        response.text,
        re.S,
    )
    assert meta and 'aria-label="Read"' in meta.group(0)


def test_the_reply_window_closing_is_an_update_without_any_new_data(world):
    """Codex on #62: 24 hours pass with nothing written; the box must not stay sendable."""
    lead_id = world.inbound("Hi")
    page = world.client.get(f"/leads/{lead_id}").text
    assert _poller(page)["w"] == "1"
    world.clock.at += timedelta(hours=24, minutes=1)

    response = _poll(world, _poller(page), typed="0")

    assert response.status_code == 200
    assert "reply window has closed" in response.text
    assert _poller(response.text)["w"] == "0"
    # And once closed, nothing new is a 204 again.
    assert _poll(world, _poller(response.text)).status_code == 204


def test_a_replacement_reply_box_says_what_it_was_made_for(world):
    """Codex on #62: the page rechecks typing when the answer lands, so the new box carries
    its draft and window (the poller goes back to the old box's if it's kept), and the notice to
    show instead of it."""
    lead_id = world.inbound("How much?")
    page = world.client.get(f"/leads/{lead_id}").text
    [draft_id] = world.draft(result())

    response = _poll(world, _poller(page), typed="0")

    box = re.search(r'<div class="reply-area" id="reply-area"[^>]*>', response.text).group(0)
    assert f'data-draft="{draft_id}"' in box
    assert 'data-window="1"' in box
    assert 'data-notice="A new suggested reply is ready. Your text is kept."' in box
    assert f'data-notice-link="/leads/{lead_id}"' in box
    assert _appended(response.text) == ""


def test_the_chat_list_and_nav_count_come_with_every_change(world):
    lead_id = world.inbound(lead="lead-1", name="Asha")
    page = world.client.get("/").text
    world.inbound(lead="lead-2", name="Bina")
    world.draft(result(), result())

    response = _poll(world, _poller(page))

    assert 'id="chat-list"' in response.text and "Bina" in response.text
    assert '<span id="nav-waiting" hx-swap-oob="true"> <span class="count">2</span>' in (
        response.text
    )
    assert 'data-waiting="2"' in response.text
    assert lead_id


def test_the_poller_pauses_while_the_tab_is_hidden(world):
    page = world.client.get("/").text
    trigger = re.search(r'<div id="live"[^>]*hx-trigger="([^"]+)"', page).group(1)
    assert "every 5s" in trigger
    assert "document.visibilityState" in trigger


def test_a_poll_with_nothing_new_costs_at_most_two_queries(world):
    lead_id = world.inbound("Hi")
    world.draft(result())
    params = _poller(world.client.get(f"/leads/{lead_id}").text)
    count = 0

    def tally(*_):
        nonlocal count
        count += 1

    event.listen(world.engine, "before_cursor_execute", tally)
    try:
        assert _poll(world, params, viewing="1").status_code == 204
    finally:
        event.remove(world.engine, "before_cursor_execute", tally)
    assert count <= 2


# ---------------------------------------------------------------- unread


def _row(page, lead_id):
    start = page.index(f'href="/leads/{lead_id}" class="chat-row"')
    return page[start : page.index("</a>", start)]


def test_a_chat_is_unread_until_the_owner_opens_it(world):
    lead_id = world.inbound("Hi", n=1)
    assert 'aria-label="Unread"' in _row(world.client.get("/").text, lead_id)

    world.client.get(f"/leads/{lead_id}")

    assert 'aria-label="Unread"' not in _row(world.client.get("/").text, lead_id)
    world.inbound("Hello?", n=2)
    assert 'aria-label="Unread"' in _row(world.client.get("/").text, lead_id)


def test_our_own_replies_never_make_a_chat_unread(world):
    lead_id = world.inbound()
    [draft_id] = world.draft(result())
    world.client.get(f"/leads/{lead_id}")
    world.client.post(f"/drafts/{draft_id}/send")

    assert 'aria-label="Unread"' not in _row(world.client.get("/").text, lead_id)


def test_a_message_that_arrives_while_the_chat_is_open_is_seen(world):
    lead_id = world.inbound("Hi", n=1)
    page = world.client.get(f"/leads/{lead_id}").text
    world.inbound("Still there?", n=2)

    _poll(world, _poller(page), viewing="1")

    with world.factory() as session:
        newest = session.scalar(select(Message.id).order_by(Message.id.desc()))
    assert _seen(world, lead_id) == newest


def test_a_chat_shown_but_not_viewed_stays_unread(world):
    lead_id = world.inbound("Hi", n=1)
    page = world.client.get(f"/leads/{lead_id}").text
    seen = _seen(world, lead_id)
    world.inbound("Still there?", n=2)

    _poll(world, _poller(page), viewing="0")

    assert _seen(world, lead_id) == seen


# ---------------------------------------------------------------- tab title


def test_the_tab_title_shows_the_waiting_count(world):
    world.inbound()
    world.draft(result())

    assert "<title>(1) Leads · Wingman</title>" in world.client.get("/leads").text


def test_no_count_in_the_title_when_nothing_waits(world):
    assert "<title>Leads · Wingman</title>" in world.client.get("/leads").text


def test_a_chat_on_screen_is_marked_read_even_when_nothing_else_changes(world):
    """Codex on #62: `/` opens the first waiting chat without marking it read; the poll that
    sees it on screen must not take the nothing-changed shortcut."""
    lead_id = world.inbound("Hi")
    world.draft(result())
    page = world.client.get("/").text
    assert _poller(page)["lead"] == str(lead_id)
    assert _poller(page)["read"] == "0"

    response = _poll(world, _poller(page), viewing="1")

    assert response.status_code == 200
    assert 'aria-label="Unread"' not in _row(response.text, lead_id)
    assert _poller(response.text)["read"] == "1"
    assert _poll(world, _poller(response.text), viewing="1").status_code == 204


def test_an_unread_chat_off_screen_stays_a_204(world):
    lead_id = world.inbound("Hi")
    world.draft(result())
    params = _poller(world.client.get("/").text)

    assert _poll(world, params, viewing="0").status_code == 204
    assert _seen(world, lead_id) is None


def test_ticks_are_redrawn_across_all_the_history_shown(world):
    """Codex on #62: not only the newest 100 bubbles with a status."""
    lead_id = world.inbound("Hi")
    with world.factory() as session:
        ids = []
        for i in range(105):
            m = Message(
                lead_id=lead_id,
                channel="simulator",
                direction="out",
                kind="text",
                body=f"Reply {i}",
                sender="owner",
                created_at=world.clock(),
                delivery_status="sent",
                delivery_status_at=world.clock(),
            )
            session.add(m)
            session.flush()
            ids.append(m.id)
        session.commit()
    page = world.client.get(f"/leads/{lead_id}?messages=200").text
    # The page shows everything, the lead's first message included.
    assert int(_poller(page)["from"]) < ids[0]
    with world.factory() as session:
        session.get(Message, ids[0]).delivery_status = "read"
        session.commit()

    response = _poll(world, _poller(page))

    assert f'id="meta-{ids[0]}" hx-swap-oob="true"' in response.text


def test_words_the_server_kept_after_a_refused_send_count_as_typed(world):
    """Codex on #62: after a 409 the owner's words are the box's starting value, so "changed
    from the starting value" can't tell they're the owner's. The box says so itself."""
    lead_id = world.inbound("How much?", n=1)
    [draft_id] = world.draft(result())
    world.inbound("And parking?", n=2)  # supersedes the draft

    page = world.client.post(f"/drafts/{draft_id}/send", data={"final_text": "My own words"})

    assert page.status_code == 409
    box = re.search(r"<textarea[^>]*>", page.text).group(0)
    assert "data-edited" in box
    # An untouched box after a normal load carries no such mark.
    fresh = world.client.get(f"/leads/{lead_id}").text
    assert "data-edited" not in re.search(r"<textarea[^>]*>", fresh).group(0)


@pytest.mark.parametrize("typed", ["0", "1"])
def test_a_new_warning_on_the_shown_draft_arrives_without_touching_the_box(world, typed):
    """Codex on #62: a delivery failure can put a warning on the pending draft the page already
    shows, with no new draft id."""
    lead_id = world.inbound("How much?", n=1)
    [first] = world.draft(result())
    world.client.post(f"/drafts/{first}/send")
    [out] = world.outbound()
    world.inbound("And parking?", n=2)
    [draft_id] = world.draft(result(reply="There is parking."))
    page = world.client.get(f"/leads/{lead_id}").text
    assert _poller(page)["warn"] == "0"
    with world.factory() as session:
        session.get(Message, out.id).delivery_status = "failed"
        session.get(Draft, draft_id).send_error = "Your last reply wasn't delivered."
        session.commit()

    response = _poll(world, _poller(page), typed=typed)

    assert re.search(r'id="reply-warning"[^>]*hx-swap-oob="true"', response.text)
    assert "Your last reply wasn&#39;t delivered." in response.text
    assert "<textarea" not in response.text
    assert _poller(response.text)["warn"] != "0"
    assert _poll(world, _poller(response.text), typed=typed).status_code == 204
