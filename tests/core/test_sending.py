from datetime import timedelta

import pytest
from sqlalchemy import select

from wingman_leads.core.messaging import MessagingCore, WindowClosed
from wingman_leads.db.models import Draft, Lead, Message

WINDOW = timedelta(hours=24)


class StubChannel:
    name = "stub"

    def __init__(self, fail: bool = False):
        self.sent: list[tuple[str, str]] = []
        self.fail = fail

    def send_text(self, to: str, text: str) -> str:
        if self.fail:
            raise ConnectionError("channel down")
        self.sent.append((to, text))
        return f"stub-{len(self.sent)}"


@pytest.fixture
def channel():
    return StubChannel()


@pytest.fixture
def core(channel):
    return MessagingCore({"stub": channel}, lambda: 20)


@pytest.fixture
def lead(core, session, now):
    result = core.receive_inbound(
        session,
        channel="stub",
        external_lead_id="lead-1",
        external_message_id="in-1",
        kind="text",
        body="How much is a ticket?",
        received_at=now,
    )
    return session.get(Lead, result.lead_id)


def outbound(session):
    return session.scalars(select(Message).where(Message.direction == "out")).all()


def test_send_text_records_outbound(core, session, channel, lead, now):
    message_id = core.send_text(
        session, lead_id=lead.id, text="₹1500 per person.", sender="owner", now=now
    )

    assert channel.sent == [("lead-1", "₹1500 per person.")]
    message = session.get(Message, message_id)
    assert (message.direction, message.kind, message.sender) == ("out", "text", "owner")
    assert (message.channel, message.external_id) == ("stub", "stub-1")
    assert message.body == "₹1500 per person."
    assert message.lead_id == lead.id
    assert message.created_at == now
    assert message.draft_id is None


def test_send_text_records_assistant_and_draft(core, session, lead, now):
    draft = Draft(
        lead_id=lead.id,
        reply="₹1500 per person.",
        model="claude-opus-5-5",
        prompt_version="p1",
        knowledge_version="k1",
        covers_up_to_message_id=1,
    )
    session.add(draft)
    session.flush()

    message_id = core.send_text(
        session,
        lead_id=lead.id,
        text=draft.reply,
        sender="assistant",
        now=now + timedelta(seconds=30),
        draft_id=draft.id,
    )

    message = session.get(Message, message_id)
    assert message.sender == "assistant"
    assert message.draft_id == draft.id
    assert draft.messages == [message]


@pytest.mark.parametrize("sender", ["assistant", "owner", "api"])
def test_send_text_records_each_sender(core, session, lead, now, sender):
    message_id = core.send_text(session, lead_id=lead.id, text="Hi", sender=sender, now=now)

    assert session.get(Message, message_id).sender == sender


def test_send_text_allowed_at_exactly_24h(core, session, channel, lead, now):
    core.send_text(session, lead_id=lead.id, text="Hi", sender="owner", now=now + WINDOW)

    assert len(channel.sent) == 1


@pytest.mark.parametrize("late", [timedelta(seconds=1), timedelta(minutes=1)])
def test_send_text_refuses_after_24h(core, session, channel, lead, now, late):
    with pytest.raises(WindowClosed) as refused:
        core.send_text(session, lead_id=lead.id, text="Hi", sender="owner", now=now + WINDOW + late)

    assert channel.sent == []
    assert outbound(session) == []
    assert "24 hours" in str(refused.value)
    assert refused.value.last_inbound_at == now


def test_send_text_refuses_lead_who_never_wrote(core, session, channel, now):
    lead = Lead(channel="stub", external_id="cold-lead")
    session.add(lead)
    session.flush()

    with pytest.raises(WindowClosed):
        core.send_text(session, lead_id=lead.id, text="Hi", sender="owner", now=now)

    assert channel.sent == []


def test_window_follows_the_latest_inbound(core, session, lead, now):
    later = now + timedelta(hours=20)
    core.receive_inbound(
        session,
        channel="stub",
        external_lead_id="lead-1",
        external_message_id="in-2",
        kind="text",
        body="Still there?",
        received_at=later,
    )

    assert core.window_open(lead, now + timedelta(hours=30))
    assert not core.window_open(lead, later + WINDOW + timedelta(seconds=1))


def test_channel_failure_stores_nothing(session, lead, now):
    core = MessagingCore({"stub": StubChannel(fail=True)}, lambda: 20)

    with pytest.raises(ConnectionError):
        core.send_text(session, lead_id=lead.id, text="Hi", sender="owner", now=now)

    assert outbound(session) == []


def test_send_text_refuses_empty_text(core, session, channel, lead, now):
    with pytest.raises(ValueError, match="text"):
        core.send_text(session, lead_id=lead.id, text="  ", sender="owner", now=now)

    assert channel.sent == []


def test_send_text_refuses_unknown_lead(core, session, now):
    with pytest.raises(LookupError):
        core.send_text(session, lead_id=999, text="Hi", sender="owner", now=now)
