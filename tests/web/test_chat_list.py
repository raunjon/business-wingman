"""The Desk's chat list: every chat, those waiting for the owner first (BW-49, direction C)."""

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event
from world import World, result

from wingman_leads.db.models import Lead, Message
from wingman_leads.web.dashboard import avatar_initials, chat_time

MUMBAI = ZoneInfo("Asia/Kolkata")


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


def _order(page, *lead_ids):
    """Where each lead's row link first appears in the page."""
    return [page.index(f'href="/leads/{i}"') for i in lead_ids]


# ---------------------------------------------------------------- what the list holds


def test_no_chats_yet_points_to_the_simulator(world):
    page = world.client.get("/").text
    assert "No chats yet" in page
    assert 'href="/simulator"' in page


def test_waiting_chats_come_first_oldest_first_then_recent_newest_first(world):
    # Ben's draft is older than Asha's; Cara and Dev were answered, Dev more recently.
    ben = world.inbound("Where is it?", lead="lead-ben", name="Ben")
    world.draft(result())
    asha = world.inbound("Price?", lead="lead-asha", name="Asha")
    world.draft(result())
    cara = world.inbound("Hi", lead="lead-cara", name="Cara")
    [cara_draft] = world.draft(result())
    world.client.post(f"/drafts/{cara_draft}/send")
    world.clock.at += timedelta(minutes=5)
    dev = world.inbound("Hello", lead="lead-dev", name="Dev")
    [dev_draft] = world.draft(result())
    world.client.post(f"/drafts/{dev_draft}/send")

    page = world.client.get("/leads/1").text

    waiting, recent = page.index("Waiting for you"), page.index("Recent")
    assert waiting < recent
    assert _order(page, ben, asha) == sorted(_order(page, ben, asha))
    assert all(waiting < p < recent for p in _order(page, ben, asha))
    assert _order(page, dev, cara) == sorted(_order(page, dev, cara))
    assert all(p > recent for p in _order(page, dev, cara))
    assert re.search(r"Waiting for you\s*<span[^>]*>2</span>", page)
    assert re.search(r"Recent\s*<span[^>]*>2</span>", page)


def test_an_answered_chat_stays_in_the_list(world):
    lead_id = world.inbound()
    [draft_id] = world.draft(result())
    world.client.post(f"/drafts/{draft_id}/send")

    page = world.client.get("/").text

    assert "Nothing waiting" in page
    assert f'href="/leads/{lead_id}"' in page


def test_a_row_shows_our_last_reply_with_its_ticks(world):
    lead_id = world.inbound()
    [draft_id] = world.draft(result(reply="See you Saturday!"))
    world.client.post(f"/drafts/{draft_id}/send")

    page = world.client.get("/").text
    row = page[page.index(f'href="/leads/{lead_id}"') :]

    assert "You:" in row[:600]
    assert "See you Saturday!" in row[:600]
    assert 'aria-label="Delivered"' in row[:600]


def test_a_waiting_row_shows_how_long_the_lead_has_waited(world):
    world.inbound()
    world.draft(result())
    world.clock.at += timedelta(minutes=12)

    assert "12 min" in world.client.get("/").text


def test_the_open_chat_is_marked_in_the_list(world):
    first = world.inbound(lead="lead-1", name="Asha")
    second = world.inbound(lead="lead-2", name="Ben")

    page = world.client.get(f"/leads/{second}").text

    assert f'href="/leads/{second}" class="chat-row" aria-current="true"' in page
    assert f'href="/leads/{first}" class="chat-row">' in page


def test_rows_carry_initials_and_a_colour_per_lead(world):
    lead_id = world.inbound(name="Asha Rao")

    page = world.client.get("/").text

    assert f'class="avatar avatar-{lead_id % 7}"' in page
    assert ">AR<" in page


# ---------------------------------------------------------------- navigation


def test_navigation_says_chats_and_keeps_the_filtered_leads_page(world):
    page = world.client.get("/").text
    assert '<a href="/" class="nav-link" aria-current="page">Chats' in page
    # BW-45 made /leads the place to filter and search every chat; the Overview links there.
    assert 'href="/leads" class="nav-link"' in page
    assert world.client.get("/leads").status_code == 200


# ---------------------------------------------------------------- priority


def test_urgent_chats_come_before_the_rest_of_the_waiting(world):
    asha = world.inbound(lead="lead-1", name="Asha")
    world.draft(result())
    cara = world.inbound("Is it safe to come alone?", lead="lead-3", name="Cara")
    world.draft(result(categories=["safety"], reply="Many guests come alone."))

    page = world.client.get("/").text

    urgent, waiting = page.index(">Urgent"), page.index("Waiting for you")
    assert urgent < page.index(f'href="/leads/{cara}"') < waiting
    assert waiting < page.index(f'href="/leads/{asha}"')
    assert "It&#39;s about a sensitive topic" in page


# ---------------------------------------------------------------- cost


def _queries_for(world, path):
    count = 0

    def tally(*_):
        nonlocal count
        count += 1

    event.listen(world.engine, "before_cursor_execute", tally)
    try:
        assert world.client.get(path).status_code == 200
    finally:
        event.remove(world.engine, "before_cursor_execute", tally)
    return count


def _seed(world, n, start=0):
    with world.factory() as session:
        for i in range(start, start + n):
            lead = Lead(channel="simulator", external_id=f"seed-{i}", display_name=f"Lead {i}")
            session.add(lead)
            session.flush()
            session.add(
                Message(
                    lead_id=lead.id,
                    channel="simulator",
                    direction="in",
                    kind="text",
                    body="Hi",
                    sender="lead",
                    created_at=world.clock(),
                )
            )
        session.commit()


def test_the_list_costs_the_same_queries_with_1000_leads(world):
    _seed(world, 3)
    few = _queries_for(world, "/")
    _seed(world, 997, start=3)
    many = _queries_for(world, "/")

    assert many == few


# ---------------------------------------------------------------- labels


NOW = datetime(2026, 12, 17, 6, 10, tzinfo=UTC)  # Thu 17 Dec, 11:40 in Mumbai


@pytest.mark.parametrize(
    ("at", "label"),
    [
        (datetime(2026, 12, 17, 5, 2, tzinfo=UTC), "10:32"),
        # 00:30 Thursday in Mumbai is still today, though it is Wednesday in UTC.
        (datetime(2026, 12, 16, 19, 0, tzinfo=UTC), "00:30"),
        (datetime(2026, 12, 16, 18, 0, tzinfo=UTC), "Yesterday"),
        (datetime(2026, 12, 14, 12, 0, tzinfo=UTC), "Mon"),
        (datetime(2026, 12, 11, 12, 0, tzinfo=UTC), "Fri"),
        (datetime(2026, 12, 10, 12, 0, tzinfo=UTC), "10 Dec"),
        (datetime(2025, 12, 30, 12, 0, tzinfo=UTC), "30 Dec 2025"),
    ],
)
def test_chat_time_labels(at, label):
    assert chat_time(at, NOW, MUMBAI) == label


@pytest.mark.parametrize(
    ("name", "initials"),
    [
        ("Asha Rao", "AR"),
        ("asha", "A"),
        ("Asha Kumari Rao", "AR"),
        ("+91 98201 44317", "17"),
        ("", "?"),
    ],
)
def test_avatar_initials(name, initials):
    assert avatar_initials(name) == initials


def test_the_list_keeps_its_scroll_place(world):
    page = world.client.get("/").text
    script = world.client.get("/static/desk.js")

    assert 'desk.js" defer></script>' in page
    assert script.status_code == 200
    assert "sessionStorage" in script.text


def test_only_chats_with_a_waiting_draft_show_a_wait(world):
    # The lead wrote, but the debounce hasn't passed: no draft yet, so it isn't waiting for you.
    world.inbound()
    world.clock.at += timedelta(minutes=5)

    page = world.client.get("/").text

    assert 'class="waited"' not in page


# ---------------------------------------------------------------- search


def test_search_narrows_the_list_by_name_number_or_message(world):
    asha = world.inbound("Is parking free?", lead="lead-1", name="Asha")
    ben = world.inbound("Hello", lead="lead-2", name="Ben")

    page = world.client.get("/?q=PARKING").text

    assert 'role="search"' in page
    assert 'value="PARKING"' in page
    assert f'href="/leads/{asha}"' in page
    assert f'href="/leads/{ben}"' not in page


def test_a_search_with_no_match_says_so(world):
    world.inbound(lead="lead-1", name="Asha")

    page = world.client.get("/?q=zebra").text

    assert "No chats match “zebra”" in page
    assert "No chats yet" not in page
