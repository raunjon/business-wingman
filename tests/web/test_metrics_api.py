"""Numbers and event deliveries on the messaging API (BW-91): the Overview's numbers, the same
as the page's, and outgoing events that are waiting or dead, with a retry that keeps each lead's
events in order."""

import json
import re
from datetime import datetime, time, timedelta
from html import unescape

import httpx
import pytest
from sqlalchemy import select
from test_conversions import choose, mark
from world import EVENTS_SECRET, EVENTS_URL, World

from wingman_leads.core.event_sender import EventSender
from wingman_leads.db.models import Event, Lead

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, events=True, api_key=KEY)
    w.login()
    yield w
    w.engine.dispose()


def get(world, url, **params):
    r = world.client.get(url, params=params, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def page_numbers(world) -> dict[str, str]:
    """The Overview page's tiles and "How it's going" rows, label → text."""
    page = unescape(world.client.get("/overview").text)
    tiles = re.findall(r'tile-count">(\d+)</span><span class="tile-label">([^<]+)<', page)
    rows = re.findall(r'<th scope="row">([^<]+)</th><td>([^<]*)</td><td>([^<]*)</td>', page)
    return {label: count for count, label in tiles} | {
        label: (today, week) for label, today, week in rows
    }


def today(world):
    return world.clock().astimezone(world.holder.current.settings.zone).date()


# ---------------------------------------------------------------- conversions


def test_the_conversion_numbers_equal_the_overview(world):
    a = world.inbound("Hi", lead="a", name="Asha")
    world.inbound("Hi", lead="b", name="Ben")
    c = world.inbound("Hi", lead="c", name="Cara")
    choose(world, c, "ev0")
    world.worker_pass()
    mark(world, a)
    mark(world, c)

    got = get(world, "/api/metrics/conversions")

    rows = {r["label"]: r for r in got["offerings"]}
    assert (
        rows["Saturday Mixer, Bandra"]["converted"],
        rows["Saturday Mixer, Bandra"]["conversations"],
    ) == (1, 2)
    assert rows["Friday Mixer, Lower Parel"]["offering_id"] == "ev0"
    assert (
        rows["Friday Mixer, Lower Parel"]["converted"],
        rows["Friday Mixer, Lower Parel"]["conversations"],
    ) == (1, 1)
    assert got["all_leads"] == {
        "offering_id": None,
        "label": "All leads",
        "conversations": 3,
        "converted": 2,
        "small_sample": True,
    }
    page = unescape(world.client.get("/overview").text)
    for r in got["offerings"]:
        assert f"{r['converted']} of {r['conversations']}" in page
    assert "2 of 3" in page


def first_seen(world, lead_id, at):
    with world.factory() as session:
        session.get(Lead, lead_id).created_at = at
        session.commit()


def test_the_date_filter_keeps_leads_first_seen_in_the_range(world):
    a = world.inbound("Hi", lead="a", name="Asha")
    b = world.inbound("Hi", lead="b", name="Ben")
    world.worker_pass()
    mark(world, a)
    mark(world, b)
    zone = world.holder.current.settings.zone
    first_day = today(world) - timedelta(days=10)
    last_day = today(world) - timedelta(days=7)
    # Late in the day, in the knowledge's zone: a UTC date would put it a day off.
    first_seen(world, a, datetime.combine(first_day, time(23, 30), zone))
    first_seen(world, b, datetime.combine(last_day, time(0, 15), zone))

    early = get(world, "/api/metrics/conversions", **{"from": first_day, "to": first_day})
    late = get(world, "/api/metrics/conversions", **{"from": last_day})
    before = get(world, "/api/metrics/conversions", to=first_day - timedelta(days=1))

    assert (early["all_leads"]["conversations"], early["all_leads"]["converted"]) == (1, 1)
    assert (late["all_leads"]["conversations"], late["all_leads"]["converted"]) == (1, 1)
    assert (before["all_leads"]["conversations"], before["offerings"]) == (0, [])
    assert get(world, "/api/metrics/conversions")["all_leads"]["conversations"] == 2
    r = world.client.get(
        "/api/metrics/conversions",
        params={"from": last_day, "to": first_day},
        headers=AUTH,
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_range"


# ---------------------------------------------------------------- overview


def test_the_overview_numbers_equal_the_page(world):
    world.inbound("How much?", lead="a", name="Asha")
    world.inbound("Hi", lead="b", name="Ben")
    world.worker_pass()

    got = get(world, "/api/metrics/overview")
    page = page_numbers(world)

    chats = got["chats"]
    assert str(chats["open"]) == page["Open chats"]
    assert str(chats["waiting"]) == page["Waiting for you"]
    assert str(chats["unanswered"]) == page["Not answered yet"]
    assert str(chats["high_priority"]) == page["High priority"]
    assert str(chats["new_today"]) == page["New leads today"]
    assert chats["new_today"] == 2
    for i, period in enumerate(("today", "week")):
        n = got["periods"][period]
        assert str(n["new_leads"]) == page["New leads"][i]
        assert str(n["messages_in"]) == page["Messages in"][i]
        assert str(n["sent_as_drafted"]) == page["Sent as drafted"][i]
        assert str(n["sent_automatically"]) == page["Sent automatically"][i]


# ---------------------------------------------------------------- event deliveries


class Receiver:
    def __init__(self):
        self.got: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.got.append(json.loads(request.content)["type"])
        return httpx.Response(200)


def deliver(world) -> Receiver:
    receiver = Receiver()
    client = httpx.Client(transport=httpx.MockTransport(receiver))
    EventSender(EVENTS_URL, EVENTS_SECRET, client=client).deliver_due(
        world.factory, now=world.clock()
    )
    return receiver


def kill_first(world) -> int:
    """Mark the oldest event dead, as a day of failures would."""
    with world.factory() as session:
        event = session.scalars(select(Event).order_by(Event.id)).first()
        event.status = "dead"
        event.attempts = 26
        event.first_attempt_at = world.clock() - timedelta(days=1)
        event.last_attempt_at = world.clock()
        event.last_error = "HTTP 503"
        session.commit()
        return event.id


def test_dead_and_pending_events_are_listed_with_their_error(world):
    world.inbound()
    dead = kill_first(world)

    got = get(world, "/api/events")
    pending = get(world, "/api/events", status="pending")

    [event] = got["events"]
    assert (event["id"], event["status"], event["type"]) == (dead, "dead", "lead.created")
    assert (event["attempts"], event["last_error"]) == (26, "HTTP 503")
    assert event["payload"]["type"] == "lead.created"
    assert got["next_cursor"] is None
    assert [e["type"] for e in pending["events"]] == ["message.received"]


def test_the_list_pages_with_a_cursor(world):
    for n in range(3):
        world.inbound("Hi", lead=f"l{n}", name=f"N{n}")

    first = get(world, "/api/events", status="pending", limit=4)
    rest = get(world, "/api/events", status="pending", limit=4, cursor=first["next_cursor"])

    ids = [e["id"] for e in first["events"] + rest["events"]]
    assert len(first["events"]) == 4 and rest["next_cursor"] is None
    assert ids == sorted(ids) and len(set(ids)) == 6
    r = world.client.get("/api/events", params={"cursor": "x"}, headers=AUTH)
    assert r.status_code == 422


def test_a_retry_delivers_and_keeps_the_lead_s_events_in_order(world):
    world.inbound()
    dead = kill_first(world)

    r = world.client.post(f"/api/events/{dead}/retry", headers=AUTH)

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending"
    assert r.json()["next_attempt_at"] is None
    receiver = deliver(world)
    assert receiver.got == ["lead.created", "message.received"]
    assert get(world, "/api/events")["events"] == []
    with world.factory() as session:
        assert {e.status for e in session.scalars(select(Event))} == {"delivered"}


def test_only_a_dead_event_is_retried(world):
    world.inbound()
    with world.factory() as session:
        pending = session.scalars(select(Event)).first().id

    r = world.client.post(f"/api/events/{pending}/retry", headers=AUTH)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "not_dead"
    r = world.client.post("/api/events/99999/retry", headers=AUTH)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "event_not_found"


def test_the_routes_need_a_key(world):
    for url in ("/api/metrics/conversions", "/api/metrics/overview", "/api/events"):
        assert world.client.get(url).status_code == 401
    assert world.client.post("/api/events/1/retry").status_code == 401
