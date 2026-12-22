"""The lead list by interest (BW-77): the Leads page and `GET /api/leads` put warm leads first,
then cool (with leads not worked out yet), then cold, each the one that wrote last first; and
filter by interest and offering. Interest only orders: every lead is listed."""

import re
from datetime import timedelta
from html import unescape

import pytest
from world import World, result

from wingman_leads.core import lead_offerings
from wingman_leads.core.views import ChatFilter, OfferingChoice, all_chats
from wingman_leads.db.models import Lead, LeadOffering

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=KEY)
    w.login()
    yield w
    w.engine.dispose()


def lead(world, name: str, level: str | None, *reasons: str) -> int:
    """A lead that writes now (a minute after the one before), at this interest level."""
    world.clock.at += timedelta(minutes=1)
    lead_id = world.inbound("Hi", lead=name, name=name)
    with world.factory() as session:
        row = session.get(Lead, lead_id)
        row.interest = level
        row.interest_reasons = list(reasons)
        session.commit()
    return lead_id


def linked(world, lead_id: int, offering_id: str, how: str) -> None:
    with world.factory() as session:
        session.add(LeadOffering(lead_id=lead_id, offering_id=offering_id, how=how))
        session.commit()


def order(page: str) -> list[int]:
    return [int(i) for i in re.findall(r'href="/leads/(\d+)" class="lead-item"', page)]


def api(world, **params) -> dict:
    response = world.client.get("/api/leads", params=params, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def test_warm_first_then_cool_then_cold_each_latest_writer_first(world):
    cool_old = lead(world, "Cara", "cool")
    warm_old = lead(world, "Ben", "warm")
    unscored = lead(world, "Dev", None)
    cold_new = lead(world, "Esha", "cold")
    warm_new = lead(world, "Asha", "warm")

    page = world.client.get("/leads").text

    # Not worked out yet counts as cool: it sorts with cool leads, by when it wrote.
    assert order(page) == [warm_new, warm_old, unscored, cool_old, cold_new]


def test_a_lead_without_signals_is_listed(world):
    quiet = world.inbound("Hi there", lead="lead-1", name="Asha")
    world.draft(result())  # no signals: the rules' `otherwise`
    new = world.inbound("Hello?", lead="lead-2", name="Ben")  # not worked out yet

    page = world.client.get("/leads").text

    assert set(order(page)) == {quiet, new}
    assert world.client.get("/leads?interest=cool").text.count('class="lead-item"') == 1


def test_each_row_shows_interest_and_its_top_reason(world):
    lead(world, "Asha", "warm", "Asked how to pay or to book", "Asked for a call")

    page = unescape(world.client.get("/leads").text)

    assert '<span class="badge interest-warm">Warm</span>' in page
    assert "Asked how to pay or to book" in page
    assert "Asked for a call" not in page  # the top reason only


def test_filter_by_interest(world):
    warm = lead(world, "Asha", "warm")
    lead(world, "Ben", "cool")
    lead(world, "Cara", "cold")

    page = world.client.get("/leads?interest=warm").text

    assert order(page) == [warm]
    assert "Remove filter: Warm" in page


def test_filter_by_offering(world):
    # EventCo: ev1 is current, ev0 past.
    chose_ev0 = lead(world, "Asha", "cool")
    linked(world, chose_ev0, "ev0", "owner")
    unlinked = lead(world, "Ben", "cool")  # the current offering, ev1
    guessed_then_chosen = lead(world, "Cara", "cool")
    linked(world, guessed_then_chosen, "ev0", "model")
    linked(world, guessed_then_chosen, "ev1", "owner")
    gone = lead(world, "Dev", "cool")
    linked(world, gone, "ev9", "owner")  # no longer in the knowledge: falls back to ev1

    ev0 = order(world.client.get("/leads?offering=ev0").text)
    ev1 = order(world.client.get("/leads?offering=ev1").text)

    assert ev0 == [chose_ev0]
    assert sorted(ev1) == sorted([unlinked, guessed_then_chosen, gone])
    # An offering the knowledge doesn't have is ignored, like any unknown filter value.
    assert len(order(world.client.get("/leads?offering=nope").text)) == 4


def test_the_offering_filter_agrees_with_each_leads_offering(world):
    leads = [lead(world, f"L{n}", "cool") for n in range(6)]
    for lead_id, rows in zip(
        leads,
        [
            [],
            [("ev0", "model")],
            [("ev0", "model"), ("ev1", "ad")],
            [("ev1", "ad"), ("ev0", "owner")],
            [("ev0", "owner"), ("ev1", "owner")],
            [("ev9", "owner"), ("ev0", "model")],
        ],
        strict=True,
    ):
        for offering_id, how in rows:
            linked(world, lead_id, offering_id, how)
    k = world.holder.current

    with world.factory() as session:
        links = lead_offerings.current_many(session, leads, k)
        for offering_id in ("ev0", "ev1"):
            choice = lead_offerings.choice(k, offering_id)
            found = all_chats(session, filters=_filter(choice))
            expected = {i for i, link in links.items() if link and link.offering_id == offering_id}
            assert {c.lead.id for c in found} == expected, offering_id


def _filter(choice: OfferingChoice | None) -> ChatFilter:
    return ChatFilter(offering=choice)


def test_offering_filter_without_a_current_offering(tmp_path):
    w = World(tmp_path)
    try:
        w.inbound("Hi", lead="a", name="A")  # linked to nothing
        chose = w.inbound("Hi", lead="b", name="B")
        linked(w, chose, "ev0", "owner")
        with w.factory() as session:
            # No offering is current: an unlinked lead is about none.
            none_current = OfferingChoice("ev0", frozenset({"ev0", "ev1"}), None)
            found = all_chats(session, filters=_filter(none_current))
            assert [c.lead.id for c in found] == [chose]
            on_ev1 = OfferingChoice("ev1", frozenset({"ev0", "ev1"}), None)
            assert all_chats(session, filters=_filter(on_ev1)) == []
    finally:
        w.engine.dispose()


def test_the_api_lists_leads_in_the_pages_order(world):
    lead(world, "Cara", "cold", "Hasn't written in two weeks")
    lead(world, "Ben", None)
    warm = lead(world, "Asha", "warm", "Asked how to pay or to book")
    linked(world, warm, "ev0", "owner")

    body = api(world)

    assert [row["id"] for row in body["leads"]] == order(world.client.get("/leads").text)
    assert body["total"] == 3 and body["next_offset"] is None
    first = body["leads"][0]
    assert first["display_name"] == "Asha"
    assert first["interest"]["level"] == "warm"
    assert first["interest"]["reasons"] == ["Asked how to pay or to book"]
    assert first["offering"] == {
        "id": "ev0",
        "name": "Friday Mixer, Lower Parel",
        "how": "owner",
        "suggested": False,
    }
    assert first["status"] == "unanswered"
    assert body["leads"][1]["interest"] is None  # Ben: not worked out yet
    # Ben has no link: the current offering, said so.
    assert body["leads"][1]["offering"]["how"] == "current"


def test_the_api_filters_and_pages(world):
    warm = [lead(world, f"W{n}", "warm") for n in range(3)]
    lead(world, "Cool", "cool")
    linked(world, warm[0], "ev0", "owner")

    first = api(world, interest="warm", limit=2)
    second = api(world, interest="warm", limit=2, offset=first["next_offset"])

    assert [r["id"] for r in first["leads"]] == [warm[2], warm[1]]
    assert first["total"] == 3 and first["next_offset"] == 2
    assert [r["id"] for r in second["leads"]] == [warm[0]]
    assert second["next_offset"] is None
    assert [r["id"] for r in api(world, offering="ev0")["leads"]] == [warm[0]]
    assert api(world, status="answered")["total"] == 0


def test_the_api_refuses_an_unknown_filter(world):
    unknown = world.client.get("/api/leads", params={"offering": "nope"}, headers=AUTH)
    assert unknown.status_code == 422
    assert unknown.json()["error"]["code"] == "invalid_request"
    bad_level = world.client.get("/api/leads", params={"interest": "hot"}, headers=AUTH)
    assert bad_level.status_code == 422


def test_the_api_needs_the_key(world):
    assert world.client.get("/api/leads").status_code == 401
