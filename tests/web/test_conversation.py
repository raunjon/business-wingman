"""The Desk's conversation pane as a messenger thread (BW-50)."""

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from world import World, result

from wingman_leads.web.dashboard import day_label

MUMBAI = ZoneInfo("Asia/Kolkata")


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


def _thread(page):
    """The conversation's <ol>, so assertions don't match the chat list or the composer."""
    start = page.index('<ol class="thread"')
    return page[start : page.index("</ol>", start)]


def _classes(thread):
    return re.findall(r'<li class="(msg [^"]*)"', thread)


# ---------------------------------------------------------------- bubbles


def test_messages_in_a_row_are_grouped_with_the_tail_on_the_last(world):
    lead_id = world.inbound("Hi", n=1)
    world.inbound("How much is it?", n=2)
    [draft_id] = world.draft(result())
    world.client.post(f"/drafts/{draft_id}/send")

    thread = _thread(world.client.get(f"/leads/{lead_id}").text)

    assert _classes(thread) == ["msg msg-in", "msg msg-in tail", "msg msg-out tail"]


def test_each_message_is_announced_with_who_and_when(world):
    lead_id = world.inbound("How much is it?", name="Asha Rao")
    [draft_id] = world.draft(result(reply="₹1500."))
    world.client.post(f"/drafts/{draft_id}/send")

    thread = _thread(world.client.get(f"/leads/{lead_id}").text)

    # START is 10:00 UTC, 15:30 in Mumbai; the reply goes after the debounce.
    assert '<span class="visually-hidden">Asha Rao, 15:30: </span>How much is it?' in thread
    assert '<span class="visually-hidden">You, 15:30: </span>₹1500.' in thread
    assert 'aria-label="Delivered"' in thread


def test_a_reply_wingman_sent_alone_is_labelled(world):
    world.set_auto("price")
    lead_id = world.inbound()
    world.draft(result())

    thread = _thread(world.client.get(f"/leads/{lead_id}").text)

    assert "Sent by Wingman" in thread
    assert '<span class="visually-hidden">Wingman, ' in thread


def test_a_reply_the_owner_sent_is_not_labelled(world):
    lead_id = world.inbound()
    [draft_id] = world.draft(result())
    world.client.post(f"/drafts/{draft_id}/send")

    assert "Sent by Wingman" not in _thread(world.client.get(f"/leads/{lead_id}").text)


def test_a_photo_or_file_shows_as_a_placeholder(world):
    with world.factory() as session:
        r = world.core.receive_inbound(
            session,
            channel="simulator",
            external_lead_id="lead-9",
            external_message_id="lead-9-m1",
            kind="other",
            body="",
            display_name="Meera",
            received_at=world.clock(),
        )
        session.commit()

    thread = _thread(world.client.get(f"/leads/{r.lead_id}").text)

    assert 'class="msg msg-in tail media"' in thread
    assert "Photo, voice note or file. Open WhatsApp to see it." in thread


# ---------------------------------------------------------------- days and the window


def test_a_day_separator_falls_at_midnight_in_the_business_zone(world):
    lead_id = world.inbound("Before midnight", n=1)  # 15:30 on 16 Dec in Mumbai
    world.clock.at += timedelta(hours=8, minutes=40)  # 18:40 UTC: 00:10 on 17 Dec in Mumbai
    world.inbound("After midnight", n=2)

    thread = _thread(world.client.get(f"/leads/{lead_id}").text)
    days = re.findall(r'<li class="day"[^>]*>([^<]+)</li>', thread)

    assert days == ["Yesterday", "Today"]
    assert thread.index("Before midnight") < thread.index("Today") < thread.index("After midnight")


def test_a_closed_window_is_a_line_where_it_closed(world):
    lead_id = world.inbound()
    world.clock.at += timedelta(hours=25)

    page = world.client.get(f"/leads/{lead_id}").text

    # 24 hours after 15:30 on 16 Dec, Mumbai time.
    assert '<li class="system">Reply window closed 17 Dec, 15:30</li>' in _thread(page)
    assert "Window closed" in page


def test_a_late_delivered_older_message_does_not_close_the_window(world):
    world.inbound("Newer", n=1)  # 15:30 on 16 Dec in Mumbai
    world.clock.at -= timedelta(hours=24)
    lead_id = world.inbound("Older, delivered late", n=2)  # 15:30 on 15 Dec, after "Newer"
    world.clock.at += timedelta(hours=25)  # an hour after "Newer"

    page = world.client.get(f"/leads/{lead_id}").text

    assert "Reply window closed" not in _thread(page)
    assert "Window closes in 23 h" in page


def test_the_header_says_how_long_the_window_has_left(world):
    lead_id = world.inbound()
    world.clock.at += timedelta(hours=21)

    page = world.client.get(f"/leads/{lead_id}").text

    assert "Window closes in 3 h" in page
    assert "Simulator" in page


# ---------------------------------------------------------------- long chats


def test_a_long_chat_shows_the_last_100_with_a_way_to_see_more(world):
    for n in range(1, 131):
        lead_id = world.inbound(f"message {n}", n=n)

    page = world.client.get(f"/leads/{lead_id}").text
    thread = _thread(page)

    assert len(_classes(thread)) == 100
    assert "message 30<" not in thread
    assert "message 31<" in thread
    assert f'href="/leads/{lead_id}?messages=200"' in thread
    assert "Show 30 earlier messages" in thread

    everything = _thread(world.client.get(f"/leads/{lead_id}?messages=200").text)
    assert len(_classes(everything)) == 130
    assert "earlier messages" not in everything


# ---------------------------------------------------------------- labels


NOW = datetime(2026, 12, 17, 6, 10, tzinfo=UTC)  # Thu 17 Dec, 11:40 in Mumbai


@pytest.mark.parametrize(
    ("at", "label"),
    [
        (datetime(2026, 12, 16, 19, 0, tzinfo=UTC), "Today"),  # 00:30 Thursday in Mumbai
        (datetime(2026, 12, 16, 18, 0, tzinfo=UTC), "Yesterday"),
        (datetime(2026, 12, 14, 12, 0, tzinfo=UTC), "Monday"),
        (datetime(2026, 12, 11, 12, 0, tzinfo=UTC), "Friday"),
        (datetime(2026, 12, 10, 12, 0, tzinfo=UTC), "Thu 10 Dec"),
        (datetime(2025, 12, 30, 12, 0, tzinfo=UTC), "Tue 30 Dec 2025"),
    ],
)
def test_day_labels(at, label):
    assert day_label(at, NOW, MUMBAI) == label
