"""Delivering events: signed, in order per lead, retried with backoff, dead after a day."""

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select
from world import EVENTS_SECRET, EVENTS_URL, START, World

from wingman_leads.channels.relay import verify_signature
from wingman_leads.core.event_sender import EventSender
from wingman_leads.db.models import Event


class Receiver:
    """A stub of the business's system: answers with `status`, records what it got."""

    def __init__(self):
        self.status = 200
        self.down_for: set[str] = set()  # lead external ids whose events fail
        self.got: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.got.append(request)
        lead = json.loads(request.content)["lead"]["external_id"]
        return httpx.Response(500 if lead in self.down_for else self.status)

    def types(self) -> list[str]:
        return [json.loads(r.content)["type"] for r in self.got]


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, events=True)
    yield w
    w.engine.dispose()


@pytest.fixture
def receiver():
    return Receiver()


def sender(world: World, receiver: Receiver) -> EventSender:
    client = httpx.Client(transport=httpx.MockTransport(receiver))
    return EventSender(EVENTS_URL, EVENTS_SECRET, client=client)


def deliver(world: World, receiver: Receiver) -> int:
    return sender(world, receiver).deliver_due(world.factory, now=world.clock())


def stored(world: World) -> list[Event]:
    with world.factory() as session:
        return list(session.scalars(select(Event).order_by(Event.id)))


def test_events_are_posted_signed_in_order_and_marked_delivered(world, receiver):
    world.inbound()

    assert deliver(world, receiver) == 2

    assert receiver.types() == ["lead.created", "message.received"]
    for request, event in zip(receiver.got, stored(world), strict=True):
        assert str(request.url) == EVENTS_URL
        assert request.headers["X-Wingman-Event"] == event.type
        assert request.headers["X-Wingman-Event-Id"] == event.event_id
        assert verify_signature(
            EVENTS_SECRET,
            request.content,
            request.headers["X-Wingman-Timestamp"],
            request.headers["X-Wingman-Signature-256"],
            now=float(request.headers["X-Wingman-Timestamp"]),
        )
        assert json.loads(request.content) == event.payload
        assert event.status == "delivered"
        assert event.delivered_at == START
    assert deliver(world, receiver) == 0  # never twice


def test_a_down_receiver_gets_retries_with_backoff(world, receiver):
    world.inbound()
    receiver.status = 503

    assert deliver(world, receiver) == 0
    first = stored(world)[0]
    assert (first.status, first.attempts) == ("pending", 1)
    assert first.next_attempt_at == START + timedelta(minutes=1)
    assert first.last_error == "HTTP 503"
    # Only the first: the lead's next event waits behind it.
    assert len(receiver.got) == 1

    world.clock.at += timedelta(seconds=30)
    assert deliver(world, receiver) == 0
    assert len(receiver.got) == 1  # not due yet

    world.clock.at += timedelta(seconds=31)
    deliver(world, receiver)
    assert stored(world)[0].attempts == 2
    assert stored(world)[0].next_attempt_at == world.clock() + timedelta(minutes=5)

    receiver.status = 200
    world.clock.at += timedelta(minutes=5)
    assert deliver(world, receiver) == 2
    assert [e.status for e in stored(world)] == ["delivered", "delivered"]


def test_one_leads_failure_doesnt_hold_up_another(world, receiver):
    world.inbound(lead="a")
    world.inbound(lead="b")
    receiver.down_for = {"a"}

    deliver(world, receiver)

    by_lead = {(e.payload["lead"]["external_id"], e.type): e.status for e in stored(world)}
    assert by_lead[("a", "lead.created")] == "pending"
    assert by_lead[("a", "message.received")] == "pending"
    assert by_lead[("b", "lead.created")] == "delivered"
    assert by_lead[("b", "message.received")] == "delivered"


def test_a_long_backlog_waiting_for_a_retry_doesnt_hold_up_another_lead(world, receiver):
    lead_a = world.inbound(lead="a")
    receiver.down_for = {"a"}
    deliver(world, receiver)  # a's first event fails and waits for its retry
    with world.factory() as session:
        first = session.scalars(select(Event).where(Event.lead_id == lead_a)).first()
        for n in range(150):  # far more than one batch, all behind a's failing event
            payload = dict(first.payload, id=f"backlog-{n}")
            session.add(
                Event(
                    event_id=f"backlog-{n}",
                    type="message.received",
                    lead_id=lead_a,
                    payload=payload,
                )
            )
        session.commit()
    world.inbound(lead="b")

    deliver(world, receiver)

    statuses = {e.status for e in stored(world) if e.payload["lead"]["external_id"] == "b"}
    assert statuses == {"delivered"}


def test_a_lead_s_events_after_a_delivered_one_follow_in_the_same_pass(world, receiver):
    world.inbound()
    world.inbound("Also parking?", n=2)

    assert deliver(world, receiver) == 3
    assert receiver.types() == ["lead.created", "message.received", "message.received"]


def test_a_connection_error_is_retried(world):
    world.inbound()

    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    client = httpx.Client(transport=httpx.MockTransport(refuse))
    EventSender(EVENTS_URL, EVENTS_SECRET, client=client).deliver_due(
        world.factory, now=world.clock()
    )

    assert stored(world)[0].last_error == "ConnectError"
    assert stored(world)[0].status == "pending"


def test_an_event_still_failing_after_a_day_is_dead(world, receiver):
    world.inbound()
    receiver.status = 500
    deliver(world, receiver)
    for _ in range(40):
        world.clock.at += timedelta(hours=1)
        deliver(world, receiver)

    first = stored(world)[0]
    assert first.status == "dead"
    # Later events of the lead go on once the one before them is dead.
    receiver.status = 200
    world.clock.at += timedelta(hours=1)
    deliver(world, receiver)
    assert stored(world)[1].status in {"delivered", "dead"}


def test_backoff_schedule():
    from wingman_leads.core.event_sender import retry_delay

    assert [retry_delay(n) for n in range(1, 7)] == [
        timedelta(minutes=1),
        timedelta(minutes=5),
        timedelta(minutes=15),
        timedelta(hours=1),
        timedelta(hours=1),
        timedelta(hours=1),
    ]
