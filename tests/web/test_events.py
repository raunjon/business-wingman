"""Which events each change writes: exactly one per action, in order per lead, none for a change
that rolled back, and none at all without EVENTS_URL."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from world import START, World, result

from wingman_leads.core.delivery import record_status
from wingman_leads.db.models import Event


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, events=True)
    yield w
    w.engine.dispose()


def events(world: World) -> list[Event]:
    with world.factory() as session:
        return list(session.scalars(select(Event).order_by(Event.id)))


def types(world: World) -> list[str]:
    return [e.type for e in events(world)]


def since(world: World, before: int) -> list[str]:
    return types(world)[before:]


def test_a_first_message_creates_the_lead_then_the_message(world):
    lead_id = world.inbound()

    [created, received] = events(world)
    assert (created.type, received.type) == ("lead.created", "message.received")
    for event in (created, received):
        assert event.lead_id == lead_id
        assert event.status == "pending"
        assert event.payload["lead"] == {
            "id": lead_id,
            "channel": "simulator",
            "external_id": "lead-1",
            "display_name": "Asha",
            "source": "live",
        }
        assert event.payload["id"] == event.event_id
        assert event.payload["type"] == event.type
    assert received.payload["data"]["message"]["text"] == "How much is the Saturday mixer?"
    assert received.payload["data"]["message"]["direction"] == "in"
    assert created.event_id != received.event_id


def test_a_second_message_is_only_a_message(world):
    world.inbound()
    world.inbound("Also parking?", n=2)
    assert types(world) == ["lead.created", "message.received", "message.received"]


def test_a_waiting_draft_needs_approval_without_knowledge_content(world):
    world.inbound()
    before = len(events(world))
    [draft_id] = world.draft(result(needs_human=True, needs_human_reason="asks for a discount"))

    interest, event, stage = events(world)[before:]
    assert stage.type == "lead.stage_changed"  # the lead's first stage (BW-78)
    assert interest.type == "lead.interest_changed"  # the lead's first level (BW-76)
    assert event.type == "draft.needs_approval"
    draft = event.payload["data"]["draft"]
    assert draft["id"] == draft_id
    assert draft["reply"] == result().reply
    assert draft["categories"] == ["price"]
    assert draft["needs_human"] is True
    assert draft["reason"] == "asks for a discount"
    assert "citations" not in draft


def test_sending_a_draft_is_a_message_then_the_decision(world):
    world.inbound()
    [draft_id] = world.draft(result())
    world.login()
    before = len(events(world))

    world.client.post(f"/drafts/{draft_id}/send", data={"final_text": "Edited: ₹1500"})

    sent, decided = events(world)[before:]
    assert sent.type == "message.sent"
    assert sent.payload["data"]["message"]["sender"] == "owner"
    assert sent.payload["data"]["message"]["draft_id"] == draft_id
    assert decided.type == "draft.decided"
    assert decided.payload["data"]["draft"]["status"] == "sent_edited"
    assert decided.payload["data"]["draft"]["final_text"] == "Edited: ₹1500"


def test_a_new_message_supersedes_the_waiting_draft(world):
    world.inbound()
    world.draft(result())
    before = len(events(world))

    world.inbound("Wait, one more thing", n=2)

    assert since(world, before) == ["message.received", "draft.decided"]
    assert events(world)[-1].payload["data"]["draft"]["status"] == "superseded"


def test_an_automatic_send_never_asks_for_approval(world):
    world.set_auto("price")
    world.inbound()
    before = len(events(world))

    world.draft(result())

    assert since(world, before) == [
        "message.sent",
        "lead.interest_changed",
        "draft.decided",
        "lead.stage_changed",  # the lead's first stage, worked out after the draft (BW-78)
    ]
    assert events(world)[-2].payload["data"]["draft"]["status"] == "auto_sent"
    assert events(world)[-4].payload["data"]["message"]["sender"] == "assistant"


def test_handled_outside_and_replied_are_decisions(world):
    lead_id = world.inbound()
    world.draft(result())
    world.login()
    before = len(events(world))

    world.client.post(f"/leads/{lead_id}/handled")

    assert since(world, before) == ["draft.decided"]
    assert events(world)[-1].payload["data"]["draft"]["status"] == "handled_outside"


def test_a_status_change_is_one_event_and_a_repeat_is_none(world):
    world.inbound()
    [draft_id] = world.draft(result())
    world.login()
    world.client.post(f"/drafts/{draft_id}/send")
    [message] = world.outbound()
    before = len(events(world))

    for _ in range(2):
        with world.factory() as session:
            record_status(
                session,
                channel=message.channel,
                external_message_id=message.external_id,
                status="read",  # simulator messages start as delivered
                at=START + timedelta(minutes=1),
                received_at=START + timedelta(minutes=1),
            )
            session.commit()

    assert since(world, before) == ["message.status_changed"]
    data = events(world)[-1].payload["data"]
    assert data["message"]["id"] == message.id
    assert data["status"] == "read"


def test_a_change_that_rolls_back_writes_no_event(world):
    with world.factory() as session:
        world.core.receive_inbound(
            session,
            channel="simulator",
            external_lead_id="lead-9",
            external_message_id="m-9",
            kind="text",
            body="Hello",
            received_at=START,
        )
        session.rollback()

    assert events(world) == []


def test_a_failed_flush_in_a_savepoint_keeps_the_events_of_what_still_commits(world):
    from sqlalchemy.exc import IntegrityError

    from wingman_leads.db.models import Lead

    with world.factory() as session:
        world.core.receive_inbound(
            session,
            channel="simulator",
            external_lead_id="lead-9",
            external_message_id="m-9",
            kind="text",
            body="Hello",
            received_at=START,
        )
        try:
            with session.begin_nested():
                session.add(Lead(channel="simulator", external_id="lead-9", source="live"))
                session.flush()
        except IntegrityError:
            pass  # recovered, as `_lock_or_create_lead` does after a concurrent first contact
        session.commit()

    assert types(world) == ["lead.created", "message.received"]


def test_events_follow_each_leads_order(world):
    world.inbound(lead="a", n=1)
    world.inbound(lead="b", n=1)
    world.inbound("again", lead="a", n=2)

    ids = [e.id for e in events(world)]
    assert ids == sorted(ids)
    lead_a = [e.type for e in events(world) if e.payload["lead"]["external_id"] == "a"]
    assert lead_a == ["lead.created", "message.received", "message.received"]


def test_no_events_without_events_url(tmp_path):
    world = World(tmp_path)
    try:
        world.inbound()
        world.draft(result())
        with world.factory() as session:
            assert session.scalar(select(func.count()).select_from(Event)) == 0
    finally:
        world.engine.dispose()
