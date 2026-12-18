import threading
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from wingman_leads.assistant.drafter import FakeDrafter
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.core.actions import DraftNotPending, approve, handled_outside, reply_myself
from wingman_leads.core.messaging import MessagingCore, WindowClosed
from wingman_leads.core.worker import process_due
from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.db.models import Draft, Lead, Message
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.notify.base import NullNotifier

DEBOUNCE = 20
REPLY = "Tickets are ₹1500, one drink included."


class RecordingChannel(SimulatorChannel):
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def send_text(self, to: str, text: str) -> str:
        self.sent.append((to, text))
        return super().send_text(to, text)


@pytest.fixture
def factory(tmp_path):
    """A file database, so a second session (a second tap on Send) sees committed work."""
    engine = make_engine(f"sqlite:///{tmp_path / 'wingman.db'}")
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def session(factory):
    with factory() as s:
        yield s


@pytest.fixture
def channel():
    return RecordingChannel()


@pytest.fixture
def core(channel):
    return MessagingCore({"simulator": channel}, lambda: DEBOUNCE)


def inbound(core, session, at, message_id="m1", body="How much is the Saturday mixer?"):
    result = core.receive_inbound(
        session,
        channel="simulator",
        external_lead_id="lead-1",
        external_message_id=message_id,
        kind="text",
        body=body,
        received_at=at,
    )
    session.commit()
    return result


def pending_draft(session, lead_id, covers, at, reply=REPLY):
    draft = Draft(
        lead_id=lead_id,
        status="pending",
        categories=["price"],
        reply=reply,
        model="fake",
        prompt_version="p1",
        knowledge_version="k1",
        covers_up_to_message_id=covers,
        created_at=at,
    )
    session.add(draft)
    lead = session.get(Lead, lead_id)
    lead.draft_due_at = None
    session.commit()
    return draft


@pytest.fixture
def waiting(core, session, now):
    """A lead who asked a question and a pending draft answering it."""
    first = inbound(core, session, now)
    draft = pending_draft(session, first.lead_id, first.message_id, now + timedelta(seconds=21))
    return first, draft


def outbound(session):
    return session.scalars(
        select(Message).where(Message.direction == "out").order_by(Message.id)
    ).all()


# ---------------------------------------------------------------- Send and Edit then send


def test_approve_sends_reply(session, core, channel, waiting, now):
    first, draft = waiting
    at = now + timedelta(minutes=5)

    approve(session, draft.id, core=core, now=at)

    session.refresh(draft)
    assert draft.status == "sent"
    assert draft.final_text == REPLY
    assert draft.decided_at == at
    assert channel.sent == [("lead-1", REPLY)]
    [message] = outbound(session)
    assert (message.sender, message.draft_id, message.body) == ("owner", draft.id, REPLY)
    lead = session.get(Lead, first.lead_id)
    assert lead.resolved_up_to_message_id == draft.covers_up_to_message_id


def test_approve_with_edit_marks_edited(session, core, channel, waiting, now):
    _, draft = waiting
    edited = "Tickets are ₹1500 and include one drink. See you Saturday!"

    approve(session, draft.id, core=core, now=now + timedelta(minutes=5), final_text=edited)

    session.refresh(draft)
    assert draft.status == "sent_edited"
    # The original stays next to what was actually sent, so edits can be measured later.
    assert (draft.reply, draft.final_text) == (REPLY, edited)
    assert channel.sent == [("lead-1", edited)]
    [message] = outbound(session)
    assert (message.sender, message.body) == ("owner", edited)


def test_approve_with_same_text_is_unedited(session, core, channel, waiting, now):
    _, draft = waiting

    approve(session, draft.id, core=core, now=now + timedelta(minutes=5), final_text=f" {REPLY}\n")

    session.refresh(draft)
    assert draft.status == "sent"
    assert channel.sent == [("lead-1", REPLY)]


def test_approve_superseded_draft_refused(session, core, channel, waiting, now):
    """Review Focus 4: the lead wrote again, so the old draft can't be sent."""
    _, draft = waiting
    inbound(core, session, now + timedelta(minutes=1), message_id="m2", body="Also, parking?")

    with pytest.raises(DraftNotPending, match="superseded"):
        approve(session, draft.id, core=core, now=now + timedelta(minutes=2))

    session.refresh(draft)
    assert draft.status == "superseded"
    assert channel.sent == [] and outbound(session) == []


def test_double_approve_sends_once(session, core, channel, waiting, now):
    _, draft = waiting
    approve(session, draft.id, core=core, now=now + timedelta(minutes=5))

    with pytest.raises(DraftNotPending, match="sent"):
        approve(session, draft.id, core=core, now=now + timedelta(minutes=6))

    assert len(channel.sent) == 1 and len(outbound(session)) == 1


def test_double_approve_from_two_sessions_sends_once(factory, core, channel, waiting, now):
    """Two taps on Send from two open pages, each holding the draft as pending."""
    _, draft = waiting
    with factory() as one, factory() as two:
        # Hold both copies: each session keeps the draft it loaded, as an open page would.
        seen = [one.get(Draft, draft.id), two.get(Draft, draft.id)]
        assert [d.status for d in seen] == ["pending", "pending"]

        approve(one, draft.id, core=core, now=now + timedelta(minutes=5))
        with pytest.raises(DraftNotPending):
            approve(two, draft.id, core=core, now=now + timedelta(minutes=5))

    assert len(channel.sent) == 1


def test_concurrent_approvals_send_once(factory, waiting, now):
    """Two Sends at the same moment: the second waits for the first, then is refused.

    On SQLite `with_for_update()` takes no lock, so the lead lock must come from a write.
    """
    _, draft = waiting
    entered, release = threading.Event(), threading.Event()

    class SlowChannel(RecordingChannel):
        def send_text(self, to, text):
            entered.set()
            release.wait(5)
            return super().send_text(to, text)

    slow = SlowChannel()
    core = MessagingCore({"simulator": slow}, lambda: DEBOUNCE)
    errors: list[Exception] = []

    def tap():
        with factory() as s:
            try:
                approve(s, draft.id, core=core, now=now + timedelta(minutes=5))
            except Exception as error:
                errors.append(error)

    first = threading.Thread(target=tap)
    first.start()
    assert entered.wait(5)
    second = threading.Thread(target=tap)
    second.start()
    second.join(0.5)  # give the second tap time to reach the channel, if nothing stops it
    release.set()
    first.join(10)
    second.join(10)

    assert len(slow.sent) == 1
    assert [type(e) for e in errors] == [DraftNotPending]


def test_approve_after_window_expires(session, core, channel, waiting, now):
    _, draft = waiting
    late = now + timedelta(hours=24, seconds=1)

    with pytest.raises(WindowClosed, match="more than 24 hours"):
        approve(session, draft.id, core=core, now=late)

    session.rollback()  # what a caller does after an error; the expiry must already be saved
    session.refresh(draft)
    assert draft.status == "expired"
    assert draft.decided_at == late
    assert channel.sent == [] and outbound(session) == []


def test_approve_unknown_draft(session, core):
    with pytest.raises(LookupError):
        approve(session, 999, core=core, now=None)


def test_approve_empty_reply_without_edit_refused(session, core, channel, now):
    """A needs-human draft has no reply text: the owner must write one (Edit) to send it."""
    first = inbound(core, session, now)
    draft = pending_draft(session, first.lead_id, first.message_id, now, reply="")

    with pytest.raises(ValueError, match="empty"):
        approve(session, draft.id, core=core, now=now + timedelta(minutes=1))

    session.refresh(draft)
    assert draft.status == "pending"
    assert channel.sent == []


def test_channel_error_leaves_draft_pending(session, core, waiting, now):
    _, draft = waiting

    class Down(SimulatorChannel):
        def send_text(self, to, text):
            raise ConnectionError("channel down")

    core.channels["simulator"] = Down()
    with pytest.raises(ConnectionError):
        approve(session, draft.id, core=core, now=now + timedelta(minutes=5))

    session.rollback()
    session.refresh(draft)
    assert draft.status == "pending"
    assert outbound(session) == []


# ---------------------------------------------------------------- Reply myself


def test_reply_myself(session, core, channel, waiting, now):
    first, draft = waiting
    at = now + timedelta(minutes=5)

    reply_myself(session, first.lead_id, "Hi! It's ₹1500, I'll call you.", core=core, now=at)

    session.refresh(draft)
    assert draft.status == "replied_by_owner"
    assert draft.decided_at == at
    assert draft.final_text is None
    [message] = outbound(session)
    assert (message.sender, message.draft_id) == ("owner", None)
    assert channel.sent == [("lead-1", "Hi! It's ₹1500, I'll call you.")]
    lead = session.get(Lead, first.lead_id)
    assert lead.resolved_up_to_message_id == first.message_id
    assert lead.draft_due_at is None


def test_reply_myself_during_debounce_cancels_draft(session, core, channel, now):
    k = load_knowledge(Path(__file__).resolve().parents[2] / "examples" / "eventco")
    first = inbound(core, session, now)
    reply_myself(
        session, first.lead_id, "Calling you now.", core=core, now=now + timedelta(seconds=5)
    )
    assert session.get(Lead, first.lead_id).draft_due_at is None

    drafter = FakeDrafter([])
    created = process_due(
        session,
        now=now + timedelta(seconds=DEBOUNCE + 1),
        knowledge=k,
        drafter=drafter,
        core=core,
        notifier=NullNotifier(),
        base_url="https://wingman.example.com",
    )
    assert created == [] and drafter.calls == []

    later = now + timedelta(minutes=1)
    inbound(core, session, later, message_id="m2", body="Thanks! And parking?")
    assert session.get(Lead, first.lead_id).draft_due_at == later + timedelta(seconds=DEBOUNCE)


def test_reply_myself_window_closed_changes_nothing(session, core, channel, waiting, now):
    first, draft = waiting

    with pytest.raises(WindowClosed):
        reply_myself(
            session, first.lead_id, "Sorry for the delay!", core=core, now=now + timedelta(hours=25)
        )

    session.rollback()
    session.refresh(draft)
    assert draft.status == "pending"
    assert session.get(Lead, first.lead_id).resolved_up_to_message_id is None
    assert channel.sent == []


# ---------------------------------------------------------------- Handled outside


def test_handled_outside(session, core, channel, waiting, now):
    first, draft = waiting
    second = inbound(core, session, now + timedelta(seconds=30), message_id="m2", body="Hello?")
    newer = pending_draft(session, first.lead_id, second.message_id, now + timedelta(seconds=51))
    at = now + timedelta(minutes=5)

    handled_outside(session, first.lead_id, now=at)

    session.refresh(newer)
    session.refresh(draft)
    assert newer.status == "handled_outside" and newer.decided_at == at
    assert draft.status == "superseded"  # already closed by the second message; left alone
    assert channel.sent == [] and outbound(session) == []
    lead = session.get(Lead, first.lead_id)
    assert lead.resolved_up_to_message_id == second.message_id
    assert lead.draft_due_at is None


def test_handled_outside_cancels_scheduled_draft(session, core, now):
    first = inbound(core, session, now)

    handled_outside(session, first.lead_id, now=now + timedelta(seconds=5))

    lead = session.get(Lead, first.lead_id)
    assert lead.draft_due_at is None
    assert lead.resolved_up_to_message_id == first.message_id


def test_watermark_never_moves_backwards(session, core, waiting, now):
    first, _ = waiting
    lead = session.get(Lead, first.lead_id)
    lead.resolved_up_to_message_id = first.message_id + 100
    session.commit()

    handled_outside(session, first.lead_id, now=now + timedelta(minutes=1))

    assert session.get(Lead, first.lead_id).resolved_up_to_message_id == first.message_id + 100


def test_unknown_lead(session, core, now):
    with pytest.raises(LookupError):
        handled_outside(session, 999, now=now)
    with pytest.raises(LookupError):
        reply_myself(session, 999, "hi", core=core, now=now)
