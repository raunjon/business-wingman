"""The API routes the parity check found missing (BW-92): replying to a lead and marking it
handled with no draft, as the Desk can, and checking the WhatsApp connection."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from world import World, result

from wingman_leads.db.models import Draft, Lead, Message

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=KEY)
    w.login()
    yield w
    w.engine.dispose()


def post(world, url, body=None):
    return world.client.post(url, json=body or {}, headers=AUTH)


def drafts(world, lead_id) -> list[str]:
    with world.factory() as session:
        return list(session.scalars(select(Draft.status).where(Draft.lead_id == lead_id)))


def test_a_reply_with_no_draft_is_sent_as_the_owner(world):
    lead = world.inbound()

    r = post(world, f"/api/leads/{lead}/reply", {"decided_by": "crm", "text": " On my way "})

    assert r.status_code == 200, r.text
    assert r.json() == {"lead_id": lead, "action": "reply"}
    assert world.channel.sent[-1][1] == "On my way"
    with world.factory() as session:
        out = session.scalars(select(Message).where(Message.direction == "out")).all()
        assert [(m.body, m.sender) for m in out] == [("On my way", "owner")]


def test_a_reply_closes_a_waiting_draft_as_the_desk_does(world):
    lead = world.inbound()
    world.draft(result())
    assert drafts(world, lead) == ["pending"]

    r = post(world, f"/api/leads/{lead}/reply", {"decided_by": "crm", "text": "Call me"})

    assert r.status_code == 200, r.text
    assert drafts(world, lead) == ["replied_by_owner"]


def test_a_reply_after_the_window_closed_is_refused(world):
    lead = world.inbound()
    world.clock.at += timedelta(hours=25)

    r = post(world, f"/api/leads/{lead}/reply", {"decided_by": "crm", "text": "Hello?"})

    assert r.status_code == 409
    assert r.json()["error"]["code"] == "window_closed"
    assert world.channel.sent == []


def test_a_failed_reply_answers_502(world):
    lead = world.inbound()
    world.channel.fail_with = "cannot_receive"

    r = post(world, f"/api/leads/{lead}/reply", {"decided_by": "crm", "text": "Hi"})

    assert r.status_code == 502
    assert r.json()["error"]["code"] == "send_failed"


def test_a_blank_reply_or_unknown_lead(world):
    lead = world.inbound()
    r = post(world, f"/api/leads/{lead}/reply", {"decided_by": "crm", "text": "   "})
    assert r.status_code == 422
    r = post(world, "/api/leads/99999/reply", {"decided_by": "crm", "text": "Hi"})
    assert r.status_code == 404


def test_handled_outside_with_no_draft(world):
    lead = world.inbound()
    world.draft(result())

    r = post(world, f"/api/leads/{lead}/handled-outside", {"decided_by": "crm"})

    assert r.status_code == 200, r.text
    assert r.json() == {"lead_id": lead, "action": "handled-outside"}
    assert drafts(world, lead) == ["handled_outside"]
    assert world.channel.sent == []
    with world.factory() as session:
        assert session.get(Lead, lead).handled_at == world.clock()


def test_the_whatsapp_check(tmp_path):
    w = World(tmp_path, whatsapp=True, api_key=KEY)
    try:
        r = w.client.post("/api/settings/whatsapp/check", headers=AUTH)
        assert r.status_code == 200, r.text
        assert r.json() == {
            "display_phone_number": "+91 98100 00000",
            "verified_name": "EventCo",
            "quality_rating": "GREEN",
        }
        w.channel.check_fails_with = "token"
        r = w.client.post("/api/settings/whatsapp/check", headers=AUTH)
        assert r.status_code == 502
        assert r.json()["error"]["code"] == "check_failed"
        assert r.json()["error"]["reason"] == "token"
        assert w.channel.checks == 2
    finally:
        w.engine.dispose()


def test_the_whatsapp_check_without_whatsapp(world):
    r = post(world, "/api/settings/whatsapp/check")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "not_connected"
