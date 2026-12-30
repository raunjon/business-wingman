"""Your system's relay and events settings, set over the API (BW-129): they win over `.env`, take
effect on the next send without a restart, and the secrets are never shown again."""

import json
import logging
import time

import httpx
import pytest
from sqlalchemy import select
from world import EVENTS_SECRET, EVENTS_URL, World, result

from wingman_leads.channels.relay import verify_signature
from wingman_leads.core.event_sender import EventSender, EventThread
from wingman_leads.core.live import cursor
from wingman_leads.db.models import Event, Lead

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
URL = "/api/integration"
INBOUND = "/api/messages/inbound"
PHONE = "919812345678"

RELAY_A = "https://system.example.com/wingman/relay-a"
RELAY_B = "https://system.example.com/wingman/relay-b"
SECRET_A = "relay-secret-a-0123456789abcdef01234567"
SECRET_B = "relay-secret-b-0123456789abcdef01234567"
EVENTS_A = "https://system.example.com/wingman/events-a"
EVENTS_SECRET_A = "events-secret-a-0123456789abcdef0123456"

ENV_RELAY = "https://env.example.com/relay"
ENV_RELAY_SECRET = "env-relay-secret-0123456789abcdef012345"


def body(relay=(RELAY_A, SECRET_A), events=(EVENTS_A, EVENTS_SECRET_A)) -> dict:
    return {
        "relay": None if relay is None else {"send_url": relay[0], "secret": relay[1]},
        "events": None if events is None else {"url": events[0], "secret": events[1]},
    }


def put(world: World, payload: dict, headers=AUTH):
    return world.client.put(URL, json=payload, headers=headers)


def get(world: World) -> dict:
    r = world.client.get(URL, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


class Receiver:
    """Your system: accepts every relay hand-over and event, recording each."""

    def __init__(self):
        self.got: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.got.append(request)
        return httpx.Response(200, json={"message_id": f"wamid.relayed-{len(self.got)}"})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.fixture
def receiver():
    return Receiver()


@pytest.fixture
def world(tmp_path, receiver):
    w = World(tmp_path, api_key=KEY, relay_client=receiver.client())
    yield w
    w.engine.dispose()


def message_in(n: int) -> dict:
    return {
        "external_lead_id": PHONE,
        "external_message_id": f"wamid.in-{n}",
        "kind": "text",
        "body": "How much is the Saturday mixer?",
        "sent_at": "2026-12-16T10:00:00+00:00",
        "display_name": "Asha",
    }


def events(world: World) -> list[Event]:
    with world.factory() as session:
        return list(session.scalars(select(Event).order_by(Event.id)))


def approve_a_reply(world: World, n: int) -> None:
    """A message from a relay lead, drafted and sent by the owner from the Desk."""
    assert world.client.post(INBOUND, json=message_in(n), headers=AUTH).status_code == 200
    [draft_id] = world.draft(result())
    world.login()
    assert world.client.post(f"/drafts/{draft_id}/send").status_code == 303


def signed_with(request: httpx.Request, secret: str) -> bool:
    return verify_signature(
        secret,
        request.content,
        request.headers["X-Wingman-Timestamp"],
        request.headers["X-Wingman-Signature-256"],
    )


def test_nothing_set_anywhere(world):
    assert get(world) == {
        "relay": {"send_url": None, "secret_set": False, "source": None},
        "events": {"url": None, "secret_set": False, "source": None},
        "updated_at": None,
    }


def test_put_then_get_round_trips_without_ever_showing_a_secret(world, caplog):
    caplog.set_level(logging.DEBUG)

    r = put(world, body())

    assert r.status_code == 200, r.text
    assert r.json() == get(world)
    assert get(world)["relay"] == {"send_url": RELAY_A, "secret_set": True, "source": "api"}
    assert get(world)["events"] == {"url": EVENTS_A, "secret_set": True, "source": "api"}
    assert get(world)["updated_at"] is not None
    world.login()
    page = world.client.get("/settings").text
    for secret in (SECRET_A, EVENTS_SECRET_A):
        assert secret not in r.text
        assert secret not in page
        assert secret not in caplog.text


def test_values_sent_win_over_env_and_null_goes_back_to_env(tmp_path):
    w = World(
        tmp_path,
        api_key=KEY,
        events=True,
        settings={"relay_send_url": ENV_RELAY, "relay_secret": ENV_RELAY_SECRET},
    )
    try:
        assert get(w)["relay"] == {"send_url": ENV_RELAY, "secret_set": True, "source": "env"}
        assert get(w)["events"] == {"url": EVENTS_URL, "secret_set": True, "source": "env"}

        assert put(w, body()).status_code == 200
        assert get(w)["relay"]["source"] == "api"
        assert get(w)["relay"]["send_url"] == RELAY_A
        assert get(w)["events"]["url"] == EVENTS_A

        assert put(w, body(relay=None, events=None)).status_code == 200
        assert get(w)["relay"] == {"send_url": ENV_RELAY, "secret_set": True, "source": "env"}
        assert get(w)["events"] == {"url": EVENTS_URL, "secret_set": True, "source": "env"}
    finally:
        w.engine.dispose()


@pytest.mark.parametrize(
    "payload",
    [
        body(relay=("ftp://system.example.com/relay", SECRET_A)),
        body(relay=("", SECRET_A)),
        body(relay=(RELAY_A, "too-short")),
        body(events=(EVENTS_A, "")),
        {"relay": {"send_url": RELAY_A}, "events": None},
        {"relay": None},
        {"relay": None, "events": None, "extra": 1},
    ],
)
def test_a_refused_change_is_422_and_changes_nothing(world, payload):
    assert put(world, body()).status_code == 200
    before = get(world)

    r = put(world, payload)

    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "invalid_request"
    assert get(world) == before


def test_no_key_is_401(world):
    assert world.client.get(URL).status_code == 401
    assert put(world, body(), headers={}).status_code == 401


def test_the_next_reply_goes_to_the_new_relay_signed_with_the_new_secret(world, receiver):
    assert put(world, body(relay=(RELAY_A, SECRET_A))).status_code == 200
    approve_a_reply(world, 1)
    assert put(world, body(relay=(RELAY_B, SECRET_B))).status_code == 200
    approve_a_reply(world, 2)

    first, second = receiver.got
    assert str(first.url) == RELAY_A and signed_with(first, SECRET_A)
    assert str(second.url) == RELAY_B and signed_with(second, SECRET_B)
    assert not signed_with(second, SECRET_A)


def test_without_a_relay_a_reply_to_a_relay_lead_is_refused(world, receiver):
    assert world.client.post(INBOUND, json=message_in(1), headers=AUTH).status_code == 200
    [draft_id] = world.draft(result())
    world.login()

    world.client.post(f"/drafts/{draft_id}/send")

    assert receiver.got == []
    assert world.outbound() == []


def test_events_set_only_over_the_api_are_written_and_delivered(world):
    world.inbound()
    assert events(world) == []

    assert put(world, body(relay=None)).status_code == 200
    world.inbound(body="And is there parking?", n=2)

    assert [e.type for e in events(world)] == ["message.received"]
    got = Receiver()
    sender = EventSender(client=got.client(), target=world.integration.events)
    assert sender.deliver_due(world.factory, now=world.clock()) == 1
    [request] = got.got
    assert str(request.url) == EVENTS_A
    assert signed_with(request, EVENTS_SECRET_A)


def test_an_event_waiting_is_signed_with_the_secret_current_when_sent(tmp_path):
    w = World(tmp_path, api_key=KEY, events=True)
    try:
        w.inbound()
        assert put(w, body(relay=None)).status_code == 200
        got = Receiver()
        sender = EventSender(client=got.client(), target=w.integration.events)

        # Written while .env's events applied: a new lead and its message.
        assert sender.deliver_due(w.factory, now=w.clock()) == 2

        for request in got.got:
            assert str(request.url) == EVENTS_A
            assert signed_with(request, EVENTS_SECRET_A)
            assert not signed_with(request, EVENTS_SECRET)
    finally:
        w.engine.dispose()


def test_events_cleared_during_a_pass_stop_it_without_counting_attempts(tmp_path):
    w = World(tmp_path, api_key=KEY)
    try:
        assert put(w, body(relay=None)).status_code == 200
        w.inbound()
        got = []

        def handler(request: httpx.Request) -> httpx.Response:
            # Your system clears its events URL while the first event is being posted.
            got.append(request)
            assert put(w, body(relay=None, events=None)).status_code == 200
            return httpx.Response(200)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        sender = EventSender(client=client, target=w.integration.events)

        assert sender.deliver_due(w.factory, now=w.clock()) == 1

        assert len(got) == 1
        rest = [e for e in events(w) if e.status != "delivered"]
        assert rest
        for event in rest:
            assert event.status == "pending"
            assert event.attempts == 0
            assert event.last_error is None
    finally:
        w.engine.dispose()


def test_with_no_events_set_the_sender_waits_and_keeps_them(tmp_path):
    w = World(tmp_path, api_key=KEY, events=True)
    try:
        w.inbound()
        got = Receiver()
        sender = EventSender(client=got.client(), target=lambda workspace_id: None)

        assert sender.deliver_due(w.factory, now=w.clock()) == 0
        assert got.got == []
        assert {e.status for e in events(w)} == {"pending"}
    finally:
        w.engine.dispose()


def test_the_running_event_thread_picks_up_events_set_over_the_api(world):
    got = Receiver()
    thread = EventThread(
        EventSender(client=got.client(), target=world.integration.events),
        world.factory,
        world.clock,
        0.01,
    )
    thread.start()
    try:
        assert put(world, body(relay=None)).status_code == 200
        world.inbound()
        deadline = time.monotonic() + 5
        while len(got.got) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        thread.stop()

    types = [json.loads(r.content)["type"] for r in got.got]
    assert "message.received" in types


def test_the_settings_page_says_where_each_value_came_from(tmp_path):
    w = World(tmp_path, api_key=KEY, events=True)
    try:
        w.login()
        page = w.client.get("/settings").text
        assert EVENTS_URL in page and "from .env" in page

        assert put(w, body()).status_code == 200
        page = w.client.get("/settings").text
        assert RELAY_A in page and EVENTS_A in page
        assert "set over the API" in page
    finally:
        w.engine.dispose()


def test_a_change_moves_the_live_cursor(world):
    with world.factory() as session:
        before = cursor(session)

    assert put(world, body()).status_code == 200

    with world.factory() as session:
        assert cursor(session) != before


def test_a_session_reused_after_events_are_turned_on_sends_only_new_changes(world):
    # A worker pass reuses one session across commits: what it committed while events were off
    # must not become events at its first commit after they are turned on.
    with world.factory() as session:
        session.add(Lead(channel="relay", external_id="+911", display_name="Before", source="live"))
        session.commit()
        assert put(world, body(relay=None)).status_code == 200
        session.add(Lead(channel="relay", external_id="+912", display_name="After", source="live"))
        session.commit()

    sent = [(e.type, e.payload["lead"]["external_id"]) for e in events(world)]
    assert sent == [("lead.created", "+912")]
