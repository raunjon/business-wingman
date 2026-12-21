"""The Overview page: counts, the most urgent chats, recent chats and open chats by category."""

import re
from datetime import timedelta

import pytest
from sqlalchemy import event
from world import World, result

from wingman_leads.db.models import Lead


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


def tiles(page: str) -> dict[str, tuple[int, str]]:
    """Each count tile's label: (count, link)."""
    found = re.findall(
        r'<a href="([^"]+)" class="tile"><span class="tile-count">(\d+)</span>'
        r'<span class="tile-label">([^<]+)</span>',
        page,
    )
    return {label: (int(n), url.replace("&amp;", "&")) for url, n, label in found}


def test_requires_login(tmp_path):
    w = World(tmp_path)
    assert w.client.get("/overview").headers["location"] == "/login"
    w.engine.dispose()


def test_no_chats(world):
    page = world.client.get("/overview").text

    assert all(n == 0 for n, _ in tiles(page).values())
    assert "Nothing urgent." in page
    assert "No chats yet." in page
    assert "No open chats." in page


def test_only_answered_chats(world):
    world.inbound()
    [draft_id] = world.draft(result())
    world.client.post(f"/drafts/{draft_id}/send")

    page = world.client.get("/overview").text

    counts = tiles(page)
    assert counts["Open chats"][0] == 0
    assert counts["New leads today"][0] == 1
    assert "Nothing urgent." in page
    assert "Asha" in page  # still under Recent
    assert "No open chats." in page


def test_a_mix(world):
    # Asha waits (price); Ben's draft is about safety (sensitive, so high); Cara is unanswered;
    # Dev was answered.
    world.inbound(lead="lead-1", name="Asha")
    world.draft(result())
    world.inbound("Is it safe to come alone?", lead="lead-2", name="Ben")
    world.draft(result(categories=["safety"], reply="Many guests come alone."))
    world.inbound("Where is it?", lead="lead-4", name="Dev")
    [dev] = world.draft(result(categories=["date_venue"], reply="At the Rooftop."))
    world.client.post(f"/drafts/{dev}/send")
    world.inbound("Hello?", lead="lead-3", name="Cara")

    page = world.client.get("/overview").text

    assert tiles(page) == {
        "Open chats": (3, "/leads?status=open"),
        "Waiting for you": (2, "/leads?status=waiting"),
        "Not answered yet": (1, "/leads?status=unanswered"),
        "High priority": (1, "/leads?priority=high"),
        "New leads today": (4, "/leads?new=today"),
    }
    high = page[page.index('id="high-title"') : page.index('id="recent-title"')]
    assert "Ben" in high and "It&#39;s about a sensitive topic" in high
    assert "Asha" not in high and "See all" not in high
    categories = page[page.index('id="categories-title"') :]
    assert '<a href="/leads?status=open&amp;category=price">' in categories
    assert "Safety" in categories and "Date and venue" not in categories


def test_applying_filters_keeps_new_today(world):
    form = world.client.get("/leads?new=today").text
    form = form[form.index('<form method="get" action="/leads"') : form.index("</form>")]
    assert '<input type="hidden" name="new" value="today">' in form

    form = world.client.get("/leads").text
    form = form[form.index('<form method="get" action="/leads"') : form.index("</form>")]
    assert 'name="new"' not in form


def test_count_links_open_matching_leads(world):
    world.inbound(lead="lead-1", name="Asha")
    world.draft(result())
    world.inbound("Hello?", lead="lead-2", name="Cara")

    for label, (n, url) in tiles(world.client.get("/overview").text).items():
        assert world.client.get(url).text.count('class="lead-item"') == n, label


def test_high_priority_shows_five_most_urgent_first_and_see_all(world):
    # Seven sensitive drafts; the window of the earliest writer closes soonest.
    for n in range(7):
        world.inbound("Is it safe?", lead=f"lead-{n}", name=f"Lead {n}")
        world.clock.at += timedelta(minutes=1)
    world.draft(*[result(categories=["safety"]) for _ in range(7)])

    page = world.client.get("/overview").text

    high = page[page.index('id="high-title"') : page.index('id="recent-title"')]
    shown = re.findall(r"<strong>(Lead \d)</strong>", high)
    assert shown == ["Lead 0", "Lead 1", "Lead 2", "Lead 3", "Lead 4"]
    assert 'href="/leads?priority=high"' in high and "See all 7" in high


def test_recent_lists_eight_newest(world):
    for n in range(10):
        world.inbound(f"Hi {n}", lead=f"lead-{n}", name=f"Lead {n}")
        world.clock.at += timedelta(minutes=1)

    page = world.client.get("/overview").text

    recent = page[page.index('id="recent-title"') : page.index('id="categories-title"')]
    assert re.findall(r"<strong>(Lead \d)</strong>", recent) == [
        f"Lead {n}" for n in range(9, 1, -1)
    ]


def test_new_today_follows_the_business_time_zone(world):
    # The clock says 10:00 UTC, 15:30 in Kolkata. 19:00 UTC the day before is 00:30 today
    # there; 18:00 UTC is 23:30 yesterday.
    asha = world.inbound(lead="lead-1", name="Asha")
    ben = world.inbound(lead="lead-2", name="Ben")
    with world.factory() as session:
        session.get(Lead, asha).created_at = world.clock() - timedelta(hours=15)
        session.get(Lead, ben).created_at = world.clock() - timedelta(hours=16)
        session.commit()

    assert tiles(world.client.get("/overview").text)["New leads today"][0] == 1


def numbers_table(page: str) -> dict[str, list[str]]:
    section = page[page.index('id="numbers-title"') :]
    rows = re.findall(
        r'<tr><th scope="row">([^<]+)</th><td>([^<]+)</td><td>([^<]+)</td></tr>', section
    )
    return {label.replace("&#39;", "'"): [today, week] for label, today, week in rows}


def test_numbers_with_no_data_show_a_dash_for_reply_time(world):
    table = numbers_table(world.client.get("/overview").text)

    assert table["Median time to first reply"] == ["—", "—"]
    assert table["New leads"] == ["0", "0"]


def test_numbers_after_a_reply(world):
    world.inbound()
    world.clock.at += timedelta(minutes=4)
    [draft_id] = world.draft(result())
    world.client.post(f"/drafts/{draft_id}/send")

    table = numbers_table(world.client.get("/overview").text)

    assert table["Messages in"] == ["1", "1"]
    assert table["Messages out"] == ["1", "1"]
    assert table["Sent as drafted"] == ["1", "1"]
    assert table["Median time to first reply"] == ["4 min", "4 min"]


def test_refreshes_itself_every_30_seconds(world):
    page = world.client.get("/overview").text
    assert 'hx-get="/overview" hx-trigger="every 30s" hx-select="#overview"' in page
    # The links inside are boosted: they must not inherit the polling's hx-select.
    assert 'hx-disinherit="*"' in page[page.index('id="overview"') : page.index("<h1>")]


def test_a_removed_category_is_counted_but_not_a_link(world):
    world.inbound(lead="lead-1", name="Asha")
    world.draft(result(categories=["parking"]))  # not in the knowledge files

    categories = world.client.get("/overview").text
    categories = categories[categories.index('id="categories-title"') :]

    assert "parking (removed)" in categories
    assert "category=parking" not in categories


def test_nav_links_overview(world):
    page = world.client.get("/overview").text
    assert '<a href="/overview" class="nav-link" aria-current="page">Overview</a>' in page


def test_fixed_number_of_queries(world):
    def statements_for_page():
        seen = []

        def count(*args):
            seen.append(args[2])

        event.listen(world.engine, "before_cursor_execute", count)
        try:
            assert world.client.get("/overview").status_code == 200
        finally:
            event.remove(world.engine, "before_cursor_execute", count)
        return len(seen)

    for n in range(3):
        world.inbound(lead=f"lead-{n}", name=f"Lead {n}")
    world.draft(*[result() for _ in range(3)])
    few = statements_for_page()
    for n in range(3, 40):
        world.inbound(lead=f"lead-{n}", name=f"Lead {n}")
    world.draft(*[result(categories=["safety"]) for _ in range(37)])
    many = statements_for_page()

    assert few == many
