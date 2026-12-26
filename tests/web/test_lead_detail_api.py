"""One lead through the messaging API (BW-86): `GET /api/leads/{id}` shows a lead as the Desk
does, `GET /api/leads/{id}/messages` pages its conversation, and `POST /api/leads/{id}/offering`
is the Desk's offering choice."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from world import World, result

from wingman_leads.assistant.schema import Signal
from wingman_leads.core.views import lead_view
from wingman_leads.db.models import (
    Draft,
    Event,
    Lead,
    LeadConversion,
    LeadOffering,
    Message,
)
from wingman_leads.web import dashboard

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=KEY, events=True)
    w.login()
    yield w
    w.engine.dispose()


def get(world, url: str, **params):
    return world.client.get(url, params=params, headers=AUTH)


def detail(world, lead_id: int) -> dict:
    r = get(world, f"/api/leads/{lead_id}")
    assert r.status_code == 200, r.text
    return r.json()


def past_offering(world) -> str:
    return next(o.id for o in world.holder.current.offerings if o.status == "past")


def busy_lead(world) -> int:
    """A lead with a reply sent, a signal, a draft waiting, an offering chosen on the Desk, a call
    outcome and a conversion."""
    lead_id = world.inbound("How much is the Saturday mixer?", n=1)
    [first] = world.draft(result())
    r = world.client.post(f"/api/drafts/{first}/send", json={"decided_by": "Riya"}, headers=AUTH)
    assert r.status_code == 200, r.text
    world.clock.at += timedelta(minutes=5)
    world.inbound("Great, how do I pay?", n=2)
    world.draft(
        result(
            needs_human=True,
            needs_human_reason="payment",
            signals=[
                Signal(type="ready_to_book", strength="clear", kind=None, quote="how do I pay")
            ],
        )
    )
    world.client.post(f"/leads/{lead_id}/outcome", data={"outcome": "maybe", "reason": "Later"})
    world.client.post(f"/leads/{lead_id}/conversions")
    # The outcome superseded the waiting draft (BW-93): drafted again, it waits once more.
    world.queue_drafts(result(needs_human=True, needs_human_reason="payment"))
    world.worker_pass()
    return lead_id


def desk(world, lead_id: int) -> dict:
    """What the Desk's info panel is built from, for the same lead."""
    with world.factory() as session:
        view = lead_view(session, lead_id, now=world.clock())
        return dashboard._reply_parts(session, view, world.holder.current, world.clock(), "card")


# ---------------------------------------------------------------- the detail


def test_the_detail_matches_what_the_desk_shows(world):
    lead_id = busy_lead(world)

    got = detail(world, lead_id)
    shown = desk(world, lead_id)

    assert got["id"] == lead_id
    assert got["channel"] == "simulator"
    assert got["status"] == "waiting"
    assert got["offering"]["id"] == shown["offering"]["id"]
    assert got["offering"]["name"] == shown["offering"]["name"]
    assert got["offering"]["how"] == shown["offering"]["how"]
    assert got["offering"]["suggested"] == shown["offering"]["suggested"]
    assert got["interest"]["level"] == shown["interest"]["level"]
    assert got["interest"]["reasons"] == shown["interest"]["reasons"]
    assert [(s["type"], s["label"], s["strength"], s["quote"]) for s in got["signals"]] == [
        (s["type"], s["label"], s["strength"], s["quote"]) for s in shown["signals"]
    ]
    stage = shown["stage"]
    assert got["stage"]["id"] == stage["current"]["id"]
    assert got["stage"]["reason"] == stage["current"]["reason"]
    facts = stage["facts"]
    assert [f["label"] for f in got["facts"]["seen"]] == facts["seen"]
    assert [f.removeprefix("offering.").replace("_", " ") for f in got["facts"]["missing"]] == (
        facts["missing"]
    )
    assert got["pending_draft"]["id"] == shown["draft"]["id"]
    assert got["pending_draft"]["reply"] == shown["draft"]["reply"]
    [conversion] = got["conversions"]
    assert (conversion["label"], conversion["current"]) == (shown["conversion"]["how"], True)
    [outcome] = got["outcomes"]
    assert (outcome["outcome"], outcome["reason"], outcome["source"]) == ("maybe", "Later", "desk")


def test_the_detail_carries_the_offering_history_oldest_first(world):
    lead_id = world.inbound()
    other = past_offering(world)
    world.client.post(f"/leads/{lead_id}/offering", data={"offering_id": other})
    world.clock.at += timedelta(minutes=1)
    world.client.post(f"/leads/{lead_id}/offering", data={"offering_id": "ev1"})

    offering = detail(world, lead_id)["offering"]

    assert (offering["id"], offering["how"]) == ("ev1", "owner")
    assert [(h["offering_id"], h["how"]) for h in offering["history"]] == [
        (other, "owner"),
        ("ev1", "owner"),
    ]


def test_a_lead_with_nothing_yet_has_empty_sections(world):
    lead_id = world.inbound()

    got = detail(world, lead_id)

    assert got["status"] == "unanswered"
    assert got["signals"] == got["outcomes"] == got["conversions"] == []
    assert got["pending_draft"] is None
    assert got["interest"] is None
    assert got["offering"]["how"] == "current"
    assert got["offering"]["history"] == []


def test_by_external_id_finds_the_lead(world):
    lead_id = world.inbound(lead="crm-42")

    r = get(world, "/api/leads/crm-42", by="external_id")
    assert r.status_code == 200, r.text
    assert r.json()["id"] == lead_id
    assert get(world, "/api/leads/crm-42", by="external_id", channel="simulator").status_code == 200
    messages = get(world, "/api/leads/crm-42/messages", by="external_id").json()
    assert messages["total"] == 1


def test_an_external_id_on_two_channels_needs_the_channel(world):
    simulated = world.inbound(lead="same")
    with world.factory() as session:
        relayed = world.core.receive_inbound(
            session,
            channel="relay",
            external_lead_id="same",
            external_message_id="relay-1",
            kind="text",
            body="Hi",
            received_at=world.clock(),
        ).lead_id
        session.commit()

    r = get(world, "/api/leads/same", by="external_id")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "ambiguous_lead"
    found = get(world, "/api/leads/same", by="external_id", channel="relay").json()
    assert found["id"] == relayed != simulated


@pytest.mark.parametrize(
    "url",
    [
        "/api/leads/999",
        "/api/leads/nope",
        "/api/leads/999/messages",
        "/api/leads/nope/messages?by=external_id",
        "/api/leads/1/messages?by=external_id&channel=relay",
    ],
)
def test_an_unknown_lead_answers_404(world, url):
    world.inbound(lead="1")

    r = world.client.get(url, headers=AUTH)

    assert r.status_code == 404
    assert r.json()["error"]["code"] == "lead_not_found"


def test_an_offering_for_an_unknown_lead_answers_404(world):
    r = world.client.post("/api/leads/999/offering", json={"offering_id": "ev1"}, headers=AUTH)

    assert r.status_code == 404
    assert r.json()["error"]["code"] == "lead_not_found"


def test_the_routes_need_a_key(world):
    lead_id = world.inbound()
    assert world.client.get(f"/api/leads/{lead_id}").status_code == 401
    assert world.client.get(f"/api/leads/{lead_id}/messages").status_code == 401
    r = world.client.post(f"/api/leads/{lead_id}/offering", json={"offering_id": "ev1"})
    assert r.status_code == 401


# ---------------------------------------------------------------- messages


def test_messages_page_newest_first(world):
    lead_id = world.inbound("one", n=1)
    for n in range(2, 6):
        world.clock.at += timedelta(minutes=1)
        world.inbound(f"message {n}", n=n)

    first = get(world, f"/api/leads/{lead_id}/messages", limit=2).json()
    second = get(world, f"/api/leads/{lead_id}/messages", limit=2, offset=2).json()
    last = get(world, f"/api/leads/{lead_id}/messages", limit=2, offset=4).json()

    assert [m["text"] for m in first["messages"]] == ["message 5", "message 4"]
    assert [m["text"] for m in second["messages"]] == ["message 3", "message 2"]
    assert [m["text"] for m in last["messages"]] == ["one"]
    assert (first["total"], first["next_offset"]) == (5, 2)
    assert (second["next_offset"], last["next_offset"]) == (4, None)


def test_messages_carry_their_delivery_status(world):
    lead_id = world.inbound()
    [draft_id] = world.draft(result())
    world.client.post(f"/api/drafts/{draft_id}/send", json={"decided_by": "Riya"}, headers=AUTH)
    with world.factory() as session:
        sent = session.scalar(select(Message).where(Message.direction == "out"))
        sent.delivery_status = "failed"
        sent.delivery_status_at = world.clock()
        sent.delivery_error_code = 131026
        sent.delivery_error = "Message undeliverable"
        session.commit()

    out, into = get(world, f"/api/leads/{lead_id}/messages").json()["messages"]

    assert (out["direction"], out["sender"], out["draft_id"]) == ("out", "owner", draft_id)
    assert (out["delivery_status"], out["delivery_error_code"]) == ("failed", 131026)
    assert out["delivery_error"] == "Message undeliverable"
    assert (into["direction"], into["delivery_status"]) == ("in", None)


# ---------------------------------------------------------------- the offering


def snapshot(world, lead_id: int) -> dict:
    """The rows and events an offering change leaves, without ids and times."""
    with world.factory() as session:
        return {
            "offerings": [
                (r.offering_id, r.how)
                for r in session.scalars(
                    select(LeadOffering)
                    .where(LeadOffering.lead_id == lead_id)
                    .order_by(LeadOffering.id)
                )
            ],
            "drafts": [
                d.status
                for d in session.scalars(
                    select(Draft).where(Draft.lead_id == lead_id).order_by(Draft.id)
                )
            ],
            "conversions": [
                (c.offering_id, c.how)
                for c in session.scalars(
                    select(LeadConversion).where(LeadConversion.lead_id == lead_id)
                )
            ],
            "draft_due": session.get(Lead, lead_id).draft_due_at,
            "events": [e.type for e in session.scalars(select(Event).order_by(Event.id))],
        }


def waiting_lead(tmp_path, name: str) -> World:
    w = World(tmp_path / name, api_key=KEY, events=True)
    w.login()
    lead_id = w.inbound()
    w.draft(result(needs_human=True, needs_human_reason="check"))
    assert lead_id == 1
    return w


def test_an_offering_change_from_the_api_leaves_what_the_desks_does(tmp_path):
    on_desk, by_api = waiting_lead(tmp_path, "desk"), waiting_lead(tmp_path, "api")
    other = past_offering(on_desk)
    try:
        r = on_desk.client.post("/leads/1/offering", data={"offering_id": other})
        assert r.status_code == 303
        r = by_api.client.post("/api/leads/1/offering", json={"offering_id": other}, headers=AUTH)
        assert r.status_code == 200, r.text

        assert snapshot(by_api, 1) == snapshot(on_desk, 1)
        assert snapshot(by_api, 1)["drafts"] == ["superseded"]
        assert r.json()["offering"]["id"] == other
        assert r.json()["offering"]["how"] == "owner"
    finally:
        on_desk.engine.dispose()
        by_api.engine.dispose()


def test_the_api_choice_wins_over_the_models_suggestion(world):
    lead_id = world.inbound()
    other = past_offering(world)
    world.draft(result(offering=other))
    assert detail(world, lead_id)["offering"]["how"] == "model"

    r = world.client.post(
        f"/api/leads/{lead_id}/offering", json={"offering_id": "ev1"}, headers=AUTH
    )

    assert (r.json()["offering"]["id"], r.json()["offering"]["how"]) == ("ev1", "owner")
    world.draft(result(offering=other))
    assert detail(world, lead_id)["offering"]["id"] == "ev1"


def test_a_confirmation_sent_counts_for_the_offering_it_was_sent_on(world):
    """The change settles what was pending first, as the Desk's does (BW-82)."""
    lead_id = world.inbound()
    with world.factory() as session:
        session.add(
            Message(
                lead_id=lead_id,
                channel="simulator",
                direction="out",
                kind="text",
                body="You're booked!",
                sender="api",
                template=world.holder.current.path.confirmation_template,
                created_at=world.clock(),
            )
        )
        session.commit()

    world.client.post(
        f"/api/leads/{lead_id}/offering",
        json={"offering_id": past_offering(world)},
        headers=AUTH,
    )

    with world.factory() as session:
        rows = session.scalars(select(LeadConversion)).all()
    assert [(c.offering_id, c.how) for c in rows] == [("ev1", "reported")]


def test_an_unknown_offering_answers_422(world):
    lead_id = world.inbound()

    r = world.client.post(
        f"/api/leads/{lead_id}/offering", json={"offering_id": "nope"}, headers=AUTH
    )

    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_request"
    assert snapshot(world, lead_id)["offerings"] == []
