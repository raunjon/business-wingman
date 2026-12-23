"""Conversions (BW-82): a lead converts when path.yaml's confirmation template is sent to it, by
Wingman or reported by the business's system, or when someone marks it converted. Once per lead
and offering.

EventCo's confirmation template is `ticket_confirmation`; its current offering is ev1.
"""

import re
import shutil
from html import unescape
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select
from world import EVENTCO, World

from wingman_leads.core import lead_offerings
from wingman_leads.db.models import Event, LeadConversion
from wingman_leads.knowledge.holder import KnowledgeHolder

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
PHONE = "919812345678"
TICKET = {
    "header 1": "Saturday Mixer, Bandra",
    "body 1": "Asha",
    "body 2": "Sat 19 Dec",
    "body 3": "7:00 PM",
    "body 4": "The Lantern Room",
    "button 1 1": "T-42",
}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, events=True, api_key=KEY)
    w.login()
    yield w
    w.engine.dispose()


def conversions(world) -> list[LeadConversion]:
    with world.factory() as session:
        return list(session.scalars(select(LeadConversion).order_by(LeadConversion.id)))


def converted_events(world) -> list[dict]:
    with world.factory() as session:
        return [
            e.payload["data"]
            for e in session.scalars(
                select(Event).where(Event.type == "lead.converted").order_by(Event.id)
            )
        ]


def send_by_hand(world, lead_id, template="ticket_confirmation", values=TICKET):
    r = world.client.post(
        f"/leads/{lead_id}/templates",
        data={"template": template, **{f"v:{k}": v for k, v in values.items()}},
    )
    assert r.status_code == 303, r.text


def relay_lead(world, phone=PHONE) -> int:
    r = world.client.post(
        "/api/messages/inbound",
        json={"external_lead_id": phone, "external_message_id": f"in.{phone}", "body": "Hi"},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    return r.json()["lead_id"]


def reported(world, n, template="ticket_confirmation", phone=PHONE):
    r = world.client.post(
        "/api/messages/outbound",
        json={
            "external_lead_id": phone,
            "external_message_id": f"out.{n}",
            "text": "Your ticket for Saturday Mixer, Bandra",
            "template": template,
        },
        headers=AUTH,
    )
    assert r.status_code == 200, r.text


def choose(world, lead_id, offering_id):
    with world.factory() as session:
        lead_offerings.choose(session, lead_id, offering_id, world.holder.current, world.clock())
        session.commit()


def mark(world, lead_id):
    return world.client.post(f"/leads/{lead_id}/conversions")


def api_mark(world, lead_id):
    return world.client.post("/api/leads/conversions", json={"lead_id": lead_id}, headers=AUTH)


# ---------------------------------------------------------------- detected


def test_wingman_sending_the_confirmation_converts_the_lead(world):
    lead_id = world.inbound("Hi! Is the Saturday one still on?")
    world.worker_pass()
    send_by_hand(world, lead_id)
    world.worker_pass()

    [c] = conversions(world)
    assert (c.lead_id, c.offering_id, c.how) == (lead_id, "ev1", "sent")
    assert c.message_id is not None
    [event] = converted_events(world)
    assert event["conversion"]["offering_id"] == "ev1"
    assert event["conversion"]["how"] == "sent"


def test_the_system_reporting_the_confirmation_converts_the_lead(world):
    lead_id = relay_lead(world)
    world.worker_pass()
    reported(world, 1)
    world.worker_pass()

    [c] = conversions(world)
    assert (c.lead_id, c.offering_id, c.how) == (lead_id, "ev1", "reported")


def test_another_template_converts_nobody(world):
    relay_lead(world)
    reported(world, 1, template="event_welcome")
    world.worker_pass()
    assert conversions(world) == []


def test_a_second_confirmation_doesnt_count_twice(world):
    relay_lead(world)
    reported(world, 1)
    world.worker_pass()
    reported(world, 2)
    world.worker_pass()

    assert len(conversions(world)) == 1
    assert len(converted_events(world)) == 1


def test_a_confirmation_counts_for_the_offering_the_lead_is_on_when_it_is_sent(world):
    """A confirmation sent for ev1 doesn't count again once the lead moves to ev0; a new one,
    sent after the move, converts it for ev0."""
    lead_id = relay_lead(world)
    reported(world, 1)
    world.worker_pass()
    reported(world, 2)  # a second ticket for ev1: counted for nothing
    world.worker_pass()

    choose(world, lead_id, "ev0")
    reported(world, 3, template="event_welcome")  # something happens: the lead is looked at
    world.worker_pass()
    assert [c.offering_id for c in conversions(world)] == ["ev1"]

    reported(world, 4)
    world.worker_pass()
    assert [c.offering_id for c in conversions(world)] == ["ev1", "ev0"]


def test_without_a_path_nothing_is_detected(tmp_path):
    copy = tmp_path / "eventco"
    shutil.copytree(EVENTCO, copy)
    (copy / "path.yaml").unlink()
    w = World(tmp_path, api_key=KEY, holder=KnowledgeHolder(copy))
    try:
        relay_lead(w)
        reported(w, 1)
        w.worker_pass()
        assert conversions(w) == []
    finally:
        w.engine.dispose()


# ---------------------------------------------------------------- marked


def test_mark_converted_on_the_desk(world):
    lead_id = world.inbound("Hi! Is the Saturday one still on?")
    world.worker_pass()
    assert "Mark converted" in world.client.get(f"/leads/{lead_id}").text

    assert mark(world, lead_id).status_code == 303
    assert mark(world, lead_id).status_code == 303  # again: nothing more

    [c] = conversions(world)
    assert (c.offering_id, c.how) == ("ev1", "desk")
    assert len(converted_events(world)) == 1
    page = unescape(world.client.get(f"/leads/{lead_id}").text)
    assert "Converted" in page and "Mark converted" not in page


def test_a_lead_marked_converted_isnt_converted_again_by_the_confirmation(world):
    lead_id = relay_lead(world)
    world.worker_pass()
    assert mark(world, lead_id).status_code == 303
    reported(world, 1)
    world.worker_pass()
    assert [c.how for c in conversions(world)] == ["desk"]


def test_mark_converted_through_the_api(world):
    lead_id = relay_lead(world)
    r = api_mark(world, lead_id)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["lead_id"], body["offering_id"], body["duplicate"]) == (lead_id, "ev1", False)

    again = api_mark(world, lead_id).json()
    assert again["duplicate"] is True and again["conversion_id"] == body["conversion_id"]
    assert [c.how for c in conversions(world)] == ["api"]
    assert api_mark(world, 999).status_code == 404


def test_mark_converted_through_the_api_by_the_systems_lead_id(world):
    lead_id = relay_lead(world)
    post = world.client.post
    r = post("/api/leads/conversions", json={"external_lead_id": PHONE}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert r.json()["lead_id"] == lead_id
    unknown = post("/api/leads/conversions", json={"external_lead_id": "1"}, headers=AUTH)
    assert unknown.status_code == 404
    both = post(
        "/api/leads/conversions",
        json={"lead_id": lead_id, "external_lead_id": PHONE},
        headers=AUTH,
    )
    assert both.status_code == 422
    assert post("/api/leads/conversions", json={}, headers=AUTH).status_code == 422


def test_mark_converted_without_a_path(tmp_path):
    copy = tmp_path / "eventco"
    shutil.copytree(EVENTCO, copy)
    (copy / "path.yaml").unlink()
    w = World(tmp_path, holder=KnowledgeHolder(copy))
    w.login()
    try:
        lead_id = w.inbound("Hi! Is the Saturday one still on?")
        assert "Mark converted" in w.client.get(f"/leads/{lead_id}").text
        assert mark(w, lead_id).status_code == 303
        assert [c.how for c in conversions(w)] == ["desk"]
    finally:
        w.engine.dispose()


# ---------------------------------------------------------------- shown


def test_the_overview_counts_conversions_per_offering(world):
    a = world.inbound("Hi", lead="a", name="Asha")
    world.inbound("Hi", lead="b", name="Ben")
    c = world.inbound("Hi", lead="c", name="Cara")
    choose(world, c, "ev0")
    world.worker_pass()
    mark(world, a)
    mark(world, c)

    page = unescape(world.client.get("/overview").text)
    section = re.search(r'<section[^>]*id="conversions".*?</section>', page, re.S).group(0)
    assert "Saturday Mixer, Bandra" in section and "1 of 2" in section
    assert "Friday Mixer, Lower Parel" in section and "1 of 1" in section
    assert "2 of 3" in section  # overall
    assert "small sample" in section


def _poller(page: str) -> dict[str, str]:
    url = re.search(r'<div id="live"[^>]*hx-get="([^"]+)"', page).group(1)
    return {k: v[0] for k, v in parse_qs(urlparse(url.replace("&amp;", "&")).query).items()}


def test_an_open_desk_sees_a_conversion(world):
    lead_id = world.inbound("Hi! Is the Saturday one still on?")
    world.worker_pass()
    page = world.client.get(f"/leads/{lead_id}").text
    api_mark(world, lead_id)

    live = world.client.get("/live", params=_poller(page))
    assert live.status_code == 200
    assert 'id="lead-path"' in live.text and "Mark converted" not in live.text


def test_a_confirmation_counts_for_its_offering_even_if_the_lead_moves_before_the_worker(world):
    """The owner moves the lead to ev0 right after its ev1 ticket went out, before the worker
    pass: the ticket still counts for ev1, and a later ev0 ticket for ev0."""
    lead_id = relay_lead(world)
    reported(world, 1)
    choose(world, lead_id, "ev0")
    world.worker_pass()
    assert [c.offering_id for c in conversions(world)] == ["ev1"]

    reported(world, 2)
    world.worker_pass()
    assert [c.offering_id for c in conversions(world)] == ["ev1", "ev0"]
