"""Drafts know the lead's status (BW-93): the worker tells the drafter the lead's stage, latest
events, last call outcome and conversion, read at drafting time; and a payment, a cancellation
or an outcome supersedes a draft written without it, so the lead is drafted again."""

import shutil
from datetime import timedelta

import pytest
import yaml
from sqlalchemy import select
from world import EVENTCO, World, result

from wingman_leads.core import lead_status
from wingman_leads.db.models import Draft, Lead, LeadEvent
from wingman_leads.knowledge.holder import KnowledgeHolder

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
PHONE = "919812345678"


@pytest.fixture
def folder(tmp_path):
    """EventCo's knowledge with one event of its own, `ticket_issued`."""
    copy = tmp_path / "eventco"
    shutil.copytree(EVENTCO, copy)
    path = yaml.safe_load((copy / "path.yaml").read_text())
    path["events"] = ["ticket_issued"]
    (copy / "path.yaml").write_text(yaml.safe_dump(path, sort_keys=False))
    return copy


@pytest.fixture
def world(tmp_path, folder):
    w = World(tmp_path, api_key=KEY, holder=KnowledgeHolder(folder))
    w.login()
    yield w
    w.engine.dispose()


def message(world: World, n: int = 1, body: str = "Is Saturday still on?") -> int:
    r = world.client.post(
        "/api/messages/inbound",
        json={"external_lead_id": PHONE, "external_message_id": f"wamid.{n}", "body": body},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    return r.json()["lead_id"]


def event(world: World, name: str, n: int, minutes_ago: int = 0) -> dict:
    r = world.client.post(
        "/api/leads/events",
        json={
            "external_lead_id": PHONE,
            "external_event_id": f"ev-{n}",
            "event": name,
            "occurred_at": (world.clock() - timedelta(minutes=minutes_ago)).isoformat(),
        },
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    return r.json()


def outcome(world: World, name: str, n: int, reason: str = "") -> None:
    r = world.client.post(
        "/api/leads/outcomes",
        json={
            "external_lead_id": PHONE,
            "external_outcome_id": f"out-{n}",
            "outcome": name,
            "reason": reason,
        },
        headers=AUTH,
    )
    assert r.status_code == 200, r.text


def waiting_draft(world: World) -> tuple[int, int]:
    """A lead with a draft waiting for the owner."""
    lead_id = message(world)
    [draft_id] = world.draft(result())
    assert world.draft_row(draft_id).status == "pending"
    return lead_id, draft_id


def due(world: World, lead_id: int) -> bool:
    with world.factory() as session:
        return session.get(Lead, lead_id).draft_due_at is not None


# ---------------------------------------------------------------- what the drafter is told


def test_a_first_message_is_drafted_knowing_only_the_stage_it_put_the_lead_at(world):
    message(world)
    world.draft(result())

    [status] = world.drafter.statuses
    assert status.stage == "Welcome"
    assert (status.events, status.outcome, status.converted_at) == ([], None, None)


def test_a_lead_with_nothing_yet_is_drafted_without_a_status(tmp_path, folder):
    (folder / "path.yaml").unlink()  # no path: no stage to tell
    w = World(tmp_path, api_key=KEY, holder=KnowledgeHolder(folder))
    try:
        message(w)
        w.draft(result())

        assert w.drafter.statuses == [None]
    finally:
        w.engine.dispose()


def test_the_drafter_is_told_each_part_of_the_status(world):
    lead_id = message(world)
    world.draft(result())  # the first message puts the lead at Welcome
    outcome(world, "converted", 1, "Booked 2 spots")
    outcome(world, "no_answer", 2, "rang twice")
    event(world, "payment_received", 1, minutes_ago=2)
    event(world, "ticket_issued", 2, minutes_ago=1)
    world.client.post("/api/leads/conversions", json={"lead_id": lead_id}, headers=AUTH)
    world.worker_pass()  # moves the lead on to Ticket
    message(world, 2, "I paid, where is my ticket?")

    world.draft(result())

    status = world.drafter.statuses[-1]
    assert status is not None
    assert status.stage == "Ticket"
    # Entered when the payment happened.
    assert status.stage_since == status.events[0].at
    # The outcome_positive a Converted outcome stores is internal: the outcome is shown instead.
    assert [e.name for e in status.events] == ["payment_received", "ticket_issued"]
    assert (status.outcome.outcome, status.outcome.reason) == ("No answer", "rang twice")
    assert status.converted_at is not None


def test_only_the_latest_events_are_told(world):
    message(world)
    for n in range(lead_status.EVENTS_SHOWN + 2):
        event(world, "ticket_issued", n, minutes_ago=60 - n)
    message(world, 2, "hi")

    world.draft(result())

    events = world.drafter.statuses[-1].events
    assert len(events) == lead_status.EVENTS_SHOWN
    assert events == sorted(events, key=lambda e: e.at)


# ---------------------------------------------------------------- drafting again


@pytest.mark.parametrize("name", ["payment_received", "cancelled"])
def test_a_payment_or_cancellation_supersedes_the_waiting_draft(world, name):
    lead_id, draft_id = waiting_draft(world)

    event(world, name, 1)

    assert world.draft_row(draft_id).status == "superseded"
    assert due(world, lead_id)
    [second] = world.worker_pass()
    assert world.draft_row(second).status == "pending"
    assert [e.name for e in world.drafter.statuses[-1].events] == [name]


def test_an_outcome_from_the_api_supersedes_the_waiting_draft(world):
    lead_id, draft_id = waiting_draft(world)

    outcome(world, "no_answer", 1)

    assert world.draft_row(draft_id).status == "superseded"
    [second] = world.worker_pass()
    assert world.drafter.statuses[-1].outcome.outcome == "No answer"
    assert world.draft_row(second).status == "pending"


def test_the_desk_drafts_again_too(world):
    lead_id, first = waiting_draft(world)
    world.client.post(f"/leads/{lead_id}/events", data={"event": "payment_received"})
    assert world.draft_row(first).status == "superseded"
    [second] = world.worker_pass()

    world.client.post(f"/leads/{lead_id}/outcome", data={"outcome": "maybe", "reason": ""})

    assert world.draft_row(second).status == "superseded"
    assert due(world, lead_id)


def test_the_business_s_own_event_keeps_the_draft(world):
    lead_id, draft_id = waiting_draft(world)

    event(world, "ticket_issued", 1)

    assert world.draft_row(draft_id).status == "pending"


def test_a_repeated_event_supersedes_nothing(world):
    waiting_draft(world)
    event(world, "payment_received", 1)
    [second] = world.worker_pass()

    assert event(world, "payment_received", 1)["duplicate"] is True

    assert world.draft_row(second).status == "pending"


def test_a_lead_with_nothing_unanswered_is_not_drafted_again(world):
    lead_id, draft_id = waiting_draft(world)
    world.client.post(f"/leads/{lead_id}/handled")

    event(world, "payment_received", 1)

    assert not due(world, lead_id)
    assert world.worker_pass() == []


def test_a_draft_written_while_a_payment_arrived_is_never_sent(world):
    message(world)
    world.set_auto("price")
    real = world.drafter.draft

    def pay_meanwhile(*args, **kwargs):
        event(world, "payment_received", 1)
        return real(*args, **kwargs)

    world.drafter.draft = pay_meanwhile
    world.draft(result())
    world.drafter.draft = real

    assert world.outbound() == []
    with world.factory() as session:
        assert session.scalars(select(Draft.status)).all() == ["superseded"]
    world.queue_drafts(result())
    world.worker_pass()
    assert [e.name for e in world.drafter.statuses[-1].events] == ["payment_received"]


def test_a_payment_since_the_last_pass_moves_the_stage_before_drafting(world):
    message(world)
    world.draft(result())  # the lead is at Welcome
    # Recorded, and the lead marked to move on, but no pass has moved it yet.
    event(world, "payment_received", 1)
    message(world, 2, "I paid, where is my ticket?")

    world.draft(result())

    status = world.drafter.statuses[-1]
    assert [e.name for e in status.events] == ["payment_received"]
    assert status.stage == "Ticket"


def test_a_payment_stored_while_the_status_is_read_is_never_sent(world, monkeypatch):
    """The mark is read before the status: a payment committed between the two must still
    supersede the draft, not pass as already known."""
    message(world)
    world.set_auto("price")
    real = lead_status.for_lead
    paid = []

    def pay_after_reading(session, lead, k):
        status = real(session, lead, k)
        if not paid:
            paid.append(1)
            session.add(
                LeadEvent(
                    lead_id=lead.id,
                    external_id="ev-race",
                    event="payment_received",
                    occurred_at=world.clock(),
                )
            )
            session.flush()
        return status

    monkeypatch.setattr(lead_status, "for_lead", pay_after_reading)
    world.draft(result())

    assert world.outbound() == []
    with world.factory() as session:
        assert session.scalars(select(Draft.status)).all() == ["superseded"]


def test_a_confirmation_since_the_last_pass_is_told_as_a_conversion(world):
    lead_id = message(world)
    world.worker_pass()
    r = world.client.post(
        "/api/messages/outbound",
        json={
            "external_lead_id": PHONE,
            "external_message_id": "out.1",
            "text": "Your ticket for Saturday Mixer, Bandra",
            "template": "ticket_confirmation",
        },
        headers=AUTH,
    )
    assert r.status_code == 200, r.text

    # Read before the pass that records the conversion.
    with world.factory() as session:
        status = lead_status.for_lead(session, session.get(Lead, lead_id), world.holder.current)
    assert status.converted_at is not None


def test_a_payment_stored_just_before_the_mark_is_read_moves_the_stage(world, monkeypatch):
    """The lead is read again after the mark: one loaded before it would still say its stage
    isn't due, and the drafter would be told the payment beside the old stage."""
    message(world)
    world.draft(result())  # the lead is at Welcome, with a draft waiting
    outcome(world, "no_answer", 1)  # drafted again; the stage isn't due
    real = lead_status.mark
    paid = []

    def pay_first(session, lead_id, *args):
        if not paid:
            paid.append(1)
            session.add(
                LeadEvent(
                    lead_id=lead_id,
                    external_id="ev-race",
                    event="payment_received",
                    occurred_at=world.clock(),
                )
            )
            session.flush()  # marks the lead stage_due in the table, not on the loaded lead
        return real(session, lead_id, *args)

    monkeypatch.setattr(lead_status, "mark", pay_first)
    world.queue_drafts(result())
    world.worker_pass()

    status = world.drafter.statuses[-1]
    assert [e.name for e in status.events] == ["payment_received"]
    assert status.stage == "Ticket"
