"""Reply buttons (BW-94): a draft from an FAQ with buttons carries them, and every send path
(the Desk and API approve, the worker's automatic send) sends them, unless the owner removes
them."""

import json
from collections.abc import Sequence

import httpx
import pytest
from sqlalchemy import select
from test_worker import (
    DEBOUNCE,
    EXAMPLES,
    RecordingNotifier,
    clean,
    due,
    inbound,
    run,
    set_auto,
)

from wingman_leads.assistant.drafter import FakeDrafter
from wingman_leads.channels.relay import RelayChannel
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.core import actions
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.db.models import Draft, Message
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import Knowledge

SLOTS = ["11 AM – 3 PM", "3 – 6 PM", "6 – 9 PM"]
CALL = dict(
    categories=["booking"],
    reply="We call between 11 AM and 9 PM. Which slot suits you?",
    citations=["faq:call-time"],
)


class ButtonChannel(SimulatorChannel):
    """Records each send, with the buttons it was given (None when left out)."""

    def __init__(self):
        self.sent: list[tuple[str, str, list[str] | None]] = []

    def send_text(self, to: str, text: str, **kwargs) -> str:
        buttons: Sequence[str] | None = kwargs.get("buttons")
        self.sent.append((to, text, None if buttons is None else list(buttons)))
        return super().send_text(to, text)


@pytest.fixture(scope="module")
def k() -> Knowledge:
    return load_knowledge(EXAMPLES / "eventco")


@pytest.fixture
def session(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'wingman.db'}")
    Base.metadata.create_all(engine)
    with make_session_factory(engine)() as s:
        yield s
    engine.dispose()


@pytest.fixture
def channel():
    return ButtonChannel()


@pytest.fixture
def core(channel):
    return MessagingCore({"simulator": channel}, lambda: DEBOUNCE)


@pytest.fixture
def notifier():
    return RecordingNotifier()


def drafted(session) -> Draft:
    return session.scalars(select(Draft).order_by(Draft.id.desc())).first()


def sent_message(session) -> Message:
    return session.scalars(select(Message).where(Message.direction == "out")).one()


def test_the_example_faq_has_call_slots(k):
    assert next(f for f in k.faqs if f.id == "call-time").buttons == SLOTS


def test_a_draft_citing_an_faq_with_buttons_carries_them(session, k, core, notifier, now):
    inbound(core, session, now, body="When will you call?")

    run(session, k, FakeDrafter([clean(**CALL)]), core, notifier, due(now))

    assert drafted(session).buttons == SLOTS


def test_the_first_cited_faq_with_buttons_wins(session, k, core, notifier, now):
    inbound(core, session, now)
    citations = ["offering:ev1", "faq:parking", "faq:call-time"]

    run(
        session,
        k,
        FakeDrafter([clean(**{**CALL, "citations": citations})]),
        core,
        notifier,
        due(now),
    )

    assert drafted(session).buttons == SLOTS


def test_a_draft_without_such_a_citation_has_none(session, k, core, notifier, now):
    inbound(core, session, now)

    run(
        session,
        k,
        FakeDrafter([clean(citations=["offering:ev1", "faq:parking"])]),
        core,
        notifier,
        due(now),
    )

    assert drafted(session).buttons is None


def test_approve_sends_the_buttons_and_stores_them(session, k, core, notifier, channel, now):
    inbound(core, session, now)
    run(session, k, FakeDrafter([clean(**CALL)]), core, notifier, due(now))
    draft = drafted(session)

    actions.approve(session, draft.id, core=core, now=due(now))

    assert channel.sent == [("lead-1", CALL["reply"], SLOTS)]
    assert sent_message(session).buttons == SLOTS


def test_an_edited_reply_keeps_the_buttons(session, k, core, notifier, channel, now):
    inbound(core, session, now)
    run(session, k, FakeDrafter([clean(**CALL)]), core, notifier, due(now))

    actions.approve(session, drafted(session).id, core=core, now=due(now), final_text="Pick one:")

    assert channel.sent == [("lead-1", "Pick one:", SLOTS)]
    assert drafted(session).status == "sent_edited"


def test_the_owner_can_send_without_the_buttons(session, k, core, notifier, channel, now):
    inbound(core, session, now)
    run(session, k, FakeDrafter([clean(**CALL)]), core, notifier, due(now))

    actions.approve(session, drafted(session).id, core=core, now=due(now), without_buttons=True)

    # Left out altogether, so a channel without buttons sends it as it always has.
    assert channel.sent == [("lead-1", CALL["reply"], None)]
    assert sent_message(session).buttons is None
    assert drafted(session).buttons == SLOTS


def test_a_draft_without_buttons_sends_without_the_argument(
    session, k, core, notifier, channel, now
):
    inbound(core, session, now)
    run(session, k, FakeDrafter([clean()]), core, notifier, due(now))

    actions.approve(session, drafted(session).id, core=core, now=due(now))

    assert channel.sent == [("lead-1", clean().reply, None)]


def test_an_automatic_send_carries_the_buttons(session, k, core, notifier, channel, now):
    inbound(core, session, now)
    set_auto(session, "booking")

    run(session, k, FakeDrafter([clean(**CALL)]), core, notifier, due(now))

    assert drafted(session).status == "auto_sent"
    assert channel.sent == [("lead-1", CALL["reply"], SLOTS)]
    assert sent_message(session).buttons == SLOTS


def test_reply_myself_sends_no_buttons(session, k, core, notifier, channel, now):
    inbound(core, session, now)
    run(session, k, FakeDrafter([clean(**CALL)]), core, notifier, due(now))
    lead_id = drafted(session).lead_id

    actions.reply_myself(session, lead_id, "I'll call you at 5.", core=core, now=due(now))

    assert channel.sent == [("lead-1", "I'll call you at 5.", None)]


def test_relay_idempotency_key_changes_with_the_buttons(session, now):
    bodies: list[bytes] = []

    def accept(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(200, json={"message_id": f"sys-{len(bodies)}"})

    client = httpx.Client(transport=httpx.MockTransport(accept))
    relay = RelayChannel("https://sys.example.com/send", "secret", client=client)
    relay_core = MessagingCore({"relay": relay}, lambda: 0)
    lead_id = relay_core.receive_inbound(
        session,
        channel="relay",
        external_lead_id="919812345678",
        external_message_id="in-1",
        kind="text",
        body="When will you call?",
        received_at=now,
    ).lead_id

    relay_core.send_text(session, lead_id=lead_id, text="Pick one", sender="owner", now=now)
    relay_core.send_text(
        session, lead_id=lead_id, text="Pick one", sender="owner", now=now, buttons=SLOTS
    )

    first, second = (json.loads(b) for b in bodies)
    assert "buttons" not in first and second["buttons"] == SLOTS
    assert first["idempotency_key"] != second["idempotency_key"]
