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


def test_answered_chat_still_listed_but_not_as_waiting(world):
    lead_id = world.inbound()
    [draft_id] = world.draft(result())
    world.client.post(f"/drafts/{draft_id}/send")

    desk = world.client.get("/").text
    # The Desk lists every chat since BW-49: an answered one under Recent, not waiting.
    assert desk.index("Recent") < desk.index(f'href="/leads/{lead_id}"')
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


# ---------------------------------------------------------------- filters, search, paging


def _three_chats(world):
    """Asha waits (price), Ben was answered (price), Cara is unanswered with no draft."""
    asha = world.inbound("How much is the Saturday mixer?", lead="lead-1", name="Asha")
    world.draft(result())
    ben = world.inbound("Where is it?", lead="lead-2", name="Ben")
    [ben_draft] = world.draft(result(reply="At the Rooftop."))
    world.client.post(f"/drafts/{ben_draft}/send")
    world.clock.at += timedelta(minutes=1)
    cara = world.inbound("Do you allow dogs?", lead="lead-3", name="Cara")
    return asha, ben, cara


def listed(page, *lead_ids):
    return [i for i in lead_ids if f'href="/leads/{i}"' in page]


def test_status_filter(world):
    asha, ben, cara = _three_chats(world)
    assert listed(world.client.get("/leads?status=waiting").text, asha, ben, cara) == [asha]
    assert listed(world.client.get("/leads?status=open").text, asha, ben, cara) == [asha, cara]
    assert listed(world.client.get("/leads?status=answered").text, asha, ben, cara) == [ben]


def test_category_priority_and_channel_filters(world):
    asha, ben, cara = _three_chats(world)
    assert listed(world.client.get("/leads?category=price").text, asha, ben, cara) == [asha, ben]
    assert listed(world.client.get("/leads?priority=low").text, asha, ben, cara) == [ben]
    assert listed(world.client.get("/leads?channel=simulator").text, asha, ben, cara) == [
        asha,
        ben,
        cara,
    ]


def test_category_filter_takes_the_drafters_other(world):
    lead = world.inbound("Do you sell hats?")
    world.draft(result(categories=["other"], needs_human=True))

    page = world.client.get("/leads?category=other").text

    assert listed(page, lead) == [lead]
    assert 'aria-label="Remove filter: Other"' in page


def test_search(world):
    asha, ben, cara = _three_chats(world)
    assert listed(world.client.get("/leads?q=DOGS").text, asha, ben, cara) == [cara]
    assert listed(world.client.get("/leads?q=asha").text, asha, ben, cara) == [asha]


def test_filters_combine_and_show_as_removable_chips(world):
    asha, ben, cara = _three_chats(world)

    page = world.client.get("/leads?status=open&category=price&q=mixer").text

    assert listed(page, asha, ben, cara) == [asha]
    assert 'aria-label="Remove filter: Open"' in page
    assert 'href="/leads?category=price&amp;q=mixer"' in page  # removes status only
    assert 'href="/leads?status=open&amp;q=mixer"' in page  # removes category only
    assert ">Clear all<" in page


def test_unknown_filter_values_are_ignored(world):
    asha, ben, cara = _three_chats(world)

    response = world.client.get(
        "/leads?status=nope&priority=urgent&category=parking&channel=fax&page=abc"
    )

    assert response.status_code == 200
    assert listed(response.text, asha, ben, cara) == [asha, ben, cara]
    assert "Remove filter" not in response.text


def test_no_match_says_so(world):
    _three_chats(world)
    page = world.client.get("/leads?q=zebra").text
    assert "No chats match" in page


def test_pages_of_fifty_with_links_that_keep_the_filters(world):
    for n in range(55):
        world.inbound(f"Hello {n}", lead=f"lead-{n}", name=f"Lead {n}")
        world.clock.at += timedelta(seconds=1)

    first = world.client.get("/leads?status=open").text
    second = world.client.get("/leads?status=open&page=2").text

    assert first.count('class="lead-item"') == 50
    assert second.count('class="lead-item"') == 5
    assert ">Lead 54<" in first and ">Lead 0<" in second
    assert 'href="/leads?status=open&amp;page=2" rel="next"' in first
    assert 'href="/leads?status=open" rel="prev"' in second
    # Past the last page shows the last page.
    assert world.client.get("/leads?status=open&page=9").text.count('class="lead-item"') == 5


def test_a_thousand_leads_load_within_the_query_budget(world):
    from sqlalchemy import event

    from wingman_leads.db.models import Draft, Lead, Message

    with world.factory() as session:
        for n in range(1000):
            lead = Lead(
                channel="simulator",
                external_id=f"+91{n:010d}",
                display_name=f"Lead {n}",
                last_inbound_at=world.clock(),
            )
            session.add(lead)
            session.flush()
            message = Message(
                lead_id=lead.id,
                channel="simulator",
                direction="in",
                kind="text",
                body=f"Question {n}",
                sender="lead",
                created_at=world.clock(),
            )
            session.add(message)
            session.flush()
            if n % 2:
                session.add(
                    Draft(
                        lead_id=lead.id,
                        categories=["price"],
                        reply="₹1500.",
                        model="fake",
                        prompt_version="p",
                        knowledge_version="k",
                        covers_up_to_message_id=message.id,
                        created_at=world.clock(),
                    )
                )
        session.commit()

    statements = []

    def count(*args):
        statements.append(args[2])

    event.listen(world.engine, "before_cursor_execute", count)
    try:
        page = world.client.get("/leads?status=open&priority=high").text
        page = world.client.get("/leads?category=price&page=3")
    finally:
        event.remove(world.engine, "before_cursor_execute", count)

    assert page.status_code == 200
    assert page.text.count('class="lead-item"') == 50
    # Per page: the count, the page of chats, the offerings of its leads (BW-74), the
    # navigation's waiting count, the live poller's cursor (BW-52) and the workspaces (BW-126).
    assert len(statements) <= 2 * 6
