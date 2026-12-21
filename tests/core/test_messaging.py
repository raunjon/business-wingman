from datetime import timedelta

import pytest
from sqlalchemy import func, select

from wingman_leads.channels.base import Channel
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.core.delivery import needs_answer_again
from wingman_leads.core.messaging import InboundResult, MessagingCore
from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.db.models import Draft, Lead, Message

DEBOUNCE = 20


@pytest.fixture
def core():
    return MessagingCore({"simulator": SimulatorChannel()}, lambda: DEBOUNCE)


def receive(core, session, at, message_id="m1", lead="lead-1", **overrides):
    fields = dict(
        channel="simulator",
        external_lead_id=lead,
        external_message_id=message_id,
        kind="text",
        body="Is the 20 December event still on?",
        received_at=at,
    )
    fields.update(overrides)
    return core.receive_inbound(session, **fields)


def make_draft(session, lead_id, status="pending", covers=1):
    draft = Draft(
        lead_id=lead_id,
        status=status,
        reply="Yes, it is.",
        model="claude-opus-5-5",
        prompt_version="p1",
        knowledge_version="k1",
        covers_up_to_message_id=covers,
    )
    session.add(draft)
    session.flush()
    return draft


def message_count(session):
    return session.scalar(select(func.count()).select_from(Message))


def test_simulator_channel_is_a_channel():
    channel = SimulatorChannel()

    assert isinstance(channel, Channel)
    assert channel.name == "simulator"
    first = channel.send_text("lead-1", "hello")
    assert first.startswith("sim-")
    assert first != channel.send_text("lead-1", "hello")


def test_inbound_creates_lead_and_schedules_draft(core, session, now):
    result = receive(core, session, now, display_name="Asha")

    assert isinstance(result, InboundResult)
    assert result.duplicate is False
    lead = session.get(Lead, result.lead_id)
    assert (lead.channel, lead.external_id, lead.display_name) == ("simulator", "lead-1", "Asha")
    assert lead.last_inbound_at == now
    assert lead.draft_due_at == now + timedelta(seconds=DEBOUNCE)
    message = session.get(Message, result.message_id)
    assert (message.direction, message.sender, message.kind) == ("in", "lead", "text")
    assert (message.channel, message.external_id) == ("simulator", "m1")
    assert message.body == "Is the 20 December event still on?"
    assert message.lead_id == lead.id


def test_existing_lead_is_reused(core, session, now):
    first = receive(core, session, now, message_id="m1")
    second = receive(core, session, now + timedelta(minutes=5), message_id="m2")

    assert second.lead_id == first.lead_id
    assert session.scalar(select(func.count()).select_from(Lead)) == 1


def test_duplicate_inbound_is_ignored(core, session, now):
    first = receive(core, session, now)
    lead = session.get(Lead, first.lead_id)
    due = lead.draft_due_at

    second = receive(core, session, now + timedelta(seconds=7))

    # The repeat answers with the message already stored, so a caller can tell it's the same.
    assert second == InboundResult(
        lead_id=first.lead_id, message_id=first.message_id, duplicate=True
    )
    assert message_count(session) == 1
    assert lead.draft_due_at == due
    assert lead.last_inbound_at == now


def test_duplicate_does_not_supersede_pending_draft(core, session, now):
    first = receive(core, session, now)
    draft = make_draft(session, first.lead_id, covers=first.message_id)

    receive(core, session, now + timedelta(seconds=30))

    assert draft.status == "pending"


def test_burst_extends_debounce(core, session, now):
    receive(core, session, now, message_id="m1")
    receive(core, session, now + timedelta(seconds=5), message_id="m2")
    result = receive(core, session, now + timedelta(seconds=9), message_id="m3")

    lead = session.get(Lead, result.lead_id)
    assert lead.draft_due_at == now + timedelta(seconds=9 + DEBOUNCE)
    assert message_count(session) == 3


def test_late_delivery_of_older_message_never_moves_times_back(core, session, now):
    receive(core, session, now + timedelta(seconds=10), message_id="m2")
    result = receive(core, session, now, message_id="m1")  # delivered late, sent earlier

    lead = session.get(Lead, result.lead_id)
    assert lead.last_inbound_at == now + timedelta(seconds=10)
    assert lead.draft_due_at == now + timedelta(seconds=10 + DEBOUNCE)
    assert result.duplicate is False


def test_debounce_is_read_on_every_message(session, now):
    seconds = [20]
    core = MessagingCore({"simulator": SimulatorChannel()}, lambda: seconds[0])

    receive(core, session, now, message_id="m1")
    seconds[0] = 45
    result = receive(core, session, now + timedelta(seconds=1), message_id="m2")

    lead = session.get(Lead, result.lead_id)
    assert lead.draft_due_at == now + timedelta(seconds=46)


def test_new_inbound_supersedes_pending_draft(core, session, now):
    first = receive(core, session, now, message_id="m1")
    pending = make_draft(session, first.lead_id, covers=first.message_id)
    sent = make_draft(session, first.lead_id, status="sent", covers=first.message_id)

    later = now + timedelta(minutes=2)
    receive(core, session, later, message_id="m2")

    assert pending.status == "superseded"
    assert pending.decided_at == later
    assert sent.status == "sent"


def test_new_inbound_leaves_other_leads_drafts_alone(core, session, now):
    mine = receive(core, session, now, message_id="m1", lead="lead-1")
    theirs = receive(core, session, now, message_id="m2", lead="lead-2")
    draft = make_draft(session, theirs.lead_id, covers=theirs.message_id)

    receive(core, session, now + timedelta(seconds=3), message_id="m3", lead="lead-1")

    assert mine.lead_id != theirs.lead_id
    assert draft.status == "pending"


def test_non_text_is_stored_as_other(core, session, now):
    result = receive(core, session, now, kind="other", body=None)

    message = session.get(Message, result.message_id)
    assert message.kind == "other"
    assert message.body is None
    # Still scheduled: the worker routes non-text messages to a human.
    assert session.get(Lead, result.lead_id).draft_due_at == now + timedelta(seconds=DEBOUNCE)


def test_text_without_body_is_refused(core, session, now):
    with pytest.raises(ValueError, match="body"):
        receive(core, session, now, body=None)

    assert message_count(session) == 0


def test_unknown_channel_is_refused(core, session, now):
    with pytest.raises(ValueError, match="channel"):
        receive(core, session, now, channel="carrier-pigeon")

    assert message_count(session) == 0


def test_duplicate_does_not_change_display_name(core, session, now):
    first = receive(core, session, now, message_id="m1", display_name="Asha")
    receive(core, session, now + timedelta(seconds=30), message_id="m2", display_name="Asha K")

    receive(core, session, now + timedelta(seconds=60), message_id="m1", display_name="Asha")

    assert session.get(Lead, first.lead_id).display_name == "Asha K"


def test_late_older_message_does_not_revert_display_name(core, session, now):
    receive(core, session, now + timedelta(seconds=10), message_id="m2", display_name="Asha K")
    result = receive(core, session, now, message_id="m1", display_name="Asha")

    assert session.get(Lead, result.lead_id).display_name == "Asha K"


def test_lock_reads_lead_committed_by_another_session(core, tmp_path, now):
    engine = make_engine(f"sqlite:///{tmp_path / 'wingman.db'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)  # expire_on_commit=False keeps stale copies
    with factory() as first, factory() as second:
        receive(core, first, now, message_id="m1")
        first.commit()
        cached = first.scalar(select(Lead))  # held, so `first` keeps this stale copy

        receive(core, second, now + timedelta(seconds=30), message_id="m2")
        second.commit()

        receive(core, first, now + timedelta(seconds=10), message_id="m3")  # delivered late
        first.commit()

        lead = first.get(Lead, cached.id)
        assert lead.last_inbound_at == now + timedelta(seconds=30)
        assert lead.draft_due_at == now + timedelta(seconds=30 + DEBOUNCE)
    engine.dispose()


def test_source_marks_a_new_lead_and_its_messages(session, now):
    core = MessagingCore({"simulator": SimulatorChannel()}, lambda: 20)
    first = core.receive_inbound(
        session,
        channel="simulator",
        external_lead_id="sim-1",
        external_message_id="s1",
        kind="text",
        body="hi",
        received_at=now,
        source="simulator",
    )
    # A later message can't relabel an existing lead.
    core.receive_inbound(
        session,
        channel="simulator",
        external_lead_id="sim-1",
        external_message_id="s2",
        kind="text",
        body="again",
        received_at=now,
    )

    lead = session.get(Lead, first.lead_id)
    assert lead.source == "simulator"
    assert {m.source for m in lead.messages} == {"simulator"}


# ---------------------------------------------------------------- record_outbound


def record(core, session, at, message_id="out-1", lead="lead-1", **overrides):
    fields = dict(
        channel="simulator",
        external_lead_id=lead,
        external_message_id=message_id,
        text="We're open till 9.",
        sent_at=at,
    )
    fields.update(overrides)
    return core.record_outbound(session, **fields)


def test_record_outbound_stores_the_message_as_sent_by_the_api(core, session, now):
    first = receive(core, session, now)

    result = record(core, session, now + timedelta(minutes=1), template="opening_hours")

    assert result.duplicate is False
    assert result.lead_id == first.lead_id
    message = session.get(Message, result.message_id)
    assert (message.direction, message.sender, message.kind) == ("out", "api", "text")
    assert (message.external_id, message.template) == ("out-1", "opening_hours")
    assert message.body == "We're open till 9."
    assert message.delivery_status is None
    assert message.created_at == now + timedelta(minutes=1)


def test_record_outbound_closes_the_waiting_draft_like_an_owner_reply(core, session, now):
    first = receive(core, session, now)
    draft = make_draft(session, first.lead_id, covers=first.message_id)

    record(core, session, now + timedelta(minutes=1))

    lead = session.get(Lead, first.lead_id)
    assert draft.status == "replied_by_owner"
    assert draft.decided_at == now + timedelta(minutes=1)
    assert lead.resolved_up_to_message_id == first.message_id
    assert lead.draft_due_at is None


def test_record_outbound_leaves_messages_that_came_after_it_unanswered(core, session, now):
    first = receive(core, session, now)
    second = receive(core, session, now + timedelta(minutes=2), message_id="m2")
    lead = session.get(Lead, first.lead_id)
    due = lead.draft_due_at

    record(core, session, now + timedelta(minutes=1))

    assert lead.resolved_up_to_message_id == first.message_id
    assert lead.draft_due_at == due
    assert second.message_id > first.message_id


def test_record_outbound_never_moves_the_watermark_back(core, session, now):
    first = receive(core, session, now)
    lead = session.get(Lead, first.lead_id)
    lead.resolved_up_to_message_id = first.message_id + 100

    record(core, session, now + timedelta(minutes=1))

    assert lead.resolved_up_to_message_id == first.message_id + 100


def test_record_outbound_repeat_is_a_duplicate(core, session, now):
    receive(core, session, now)
    first = record(core, session, now)

    second = record(core, session, now + timedelta(minutes=5), text="different")

    assert second == InboundResult(
        lead_id=first.lead_id, message_id=first.message_id, duplicate=True
    )
    assert message_count(session) == 2


def test_record_outbound_creates_an_unknown_lead_without_scheduling_a_draft(core, session, now):
    result = record(core, session, now, lead="new-lead", display_name="Ravi")

    lead = session.get(Lead, result.lead_id)
    assert (lead.external_id, lead.display_name) == ("new-lead", "Ravi")
    assert lead.draft_due_at is None
    assert lead.last_inbound_at is None


def test_record_outbound_keeps_a_known_name(core, session, now):
    first = receive(core, session, now, display_name="Asha")

    record(core, session, now, display_name="Someone else")

    assert session.get(Lead, first.lead_id).display_name == "Asha"


def test_record_outbound_refuses_an_unknown_channel_or_empty_text(core, session, now):
    with pytest.raises(ValueError):
        record(core, session, now, channel="nowhere")
    with pytest.raises(ValueError):
        record(core, session, now, text="  ")


def test_record_outbound_never_resolves_a_later_message_that_arrived_first(core, session, now):
    # The 10:02 message is stored first; the 10:00 one arrives late with a higher id.
    later = receive(core, session, now + timedelta(minutes=2), message_id="m-later")
    earlier = receive(core, session, now, message_id="m-earlier")
    assert earlier.message_id > later.message_id
    lead = session.get(Lead, later.lead_id)
    due = lead.draft_due_at

    record(core, session, now + timedelta(minutes=1))

    # Nothing can be marked answered without also covering the unanswered 10:02 message.
    assert lead.resolved_up_to_message_id is None
    assert lead.draft_due_at == due


def test_record_outbound_answers_a_late_message_once_the_later_one_is_answered(core, session, now):
    # The 10:02 message arrived first and is already answered; the 10:00 one arrives late.
    later = receive(core, session, now + timedelta(minutes=2), message_id="m-later")
    lead = session.get(Lead, later.lead_id)
    lead.resolved_up_to_message_id = later.message_id
    earlier = receive(core, session, now, message_id="m-earlier")
    draft = Draft(
        lead_id=lead.id,
        status="pending",
        reply="Yes",
        model="claude-opus-5-5",
        prompt_version="p1",
        knowledge_version="k1",
        covers_up_to_message_id=earlier.message_id,
    )
    session.add(draft)
    session.flush()

    record(core, session, now + timedelta(minutes=1))

    assert lead.resolved_up_to_message_id == earlier.message_id
    assert draft.status == "replied_by_owner"
    assert lead.draft_due_at is None


def test_a_message_delivered_after_the_systems_reply_to_it_is_answered(core, session, now):
    receive(core, session, now - timedelta(minutes=5), message_id="m0")
    record(core, session, now + timedelta(minutes=1))
    late = receive(core, session, now, message_id="m-late")

    lead = session.get(Lead, late.lead_id)
    assert lead.resolved_up_to_message_id == late.message_id
    assert lead.draft_due_at is None


def test_a_late_message_never_hides_a_newer_unanswered_one(core, session, now):
    receive(core, session, now - timedelta(minutes=5), message_id="m0")
    record(core, session, now + timedelta(minutes=1))
    newer = receive(core, session, now + timedelta(minutes=5), message_id="m-newer")
    lead = session.get(Lead, newer.lead_id)
    due = lead.draft_due_at

    receive(core, session, now, message_id="m-late")

    assert lead.resolved_up_to_message_id < newer.message_id
    assert lead.draft_due_at is not None and lead.draft_due_at >= due


def test_only_the_systems_reported_replies_answer_late_messages(core, session, now):
    first = receive(core, session, now - timedelta(minutes=5), message_id="m0")
    core.send_text(
        session,
        lead_id=first.lead_id,
        text="Hi!",
        sender="assistant",
        now=now + timedelta(minutes=1),
    )
    late = receive(core, session, now, message_id="m-late")

    lead = session.get(Lead, late.lead_id)
    assert lead.draft_due_at is not None


def test_a_reply_reported_failed_answers_no_late_message(core, session, now):
    receive(core, session, now - timedelta(minutes=5), message_id="m0")
    reply = record(core, session, now + timedelta(minutes=1))
    session.get(Message, reply.message_id).delivery_status = "failed"
    session.flush()

    late = receive(core, session, now, message_id="m-late")

    lead = session.get(Lead, late.lead_id)
    assert lead.resolved_up_to_message_id != late.message_id
    assert lead.draft_due_at is not None


def failed_reply_after_an_answered_one(core, session, now):
    """A question at 10:01 answered at 10:02; a question at 10:03 whose 10:04 reply failed."""
    minute = timedelta(minutes=1)
    receive(core, session, now + minute, message_id="q1")
    record(core, session, now + 2 * minute, message_id="r1")
    receive(core, session, now + 3 * minute, message_id="q2")
    failed = record(core, session, now + 4 * minute, message_id="r2")
    message = session.get(Message, failed.message_id)
    message.delivery_status = "failed"
    assert needs_answer_again(
        session, message, "Gone.", now=now + 5 * minute, knowledge_version="k"
    )


def test_a_late_message_keeps_the_lead_of_a_failed_reply_waiting(core, session, now):
    failed_reply_after_an_answered_one(core, session, now)

    late = receive(core, session, now, message_id="m-late")

    lead = session.get(Lead, late.lead_id)
    assert lead.resolved_up_to_message_id != late.message_id
    assert lead.draft_due_at is not None


def test_late_messages_in_a_row_keep_the_lead_of_a_failed_reply_waiting(core, session, now):
    failed_reply_after_an_answered_one(core, session, now)

    receive(core, session, now, message_id="m-late-1")
    late = receive(core, session, now + timedelta(seconds=30), message_id="m-late-2")

    lead = session.get(Lead, late.lead_id)
    assert lead.resolved_up_to_message_id != late.message_id
    assert lead.draft_due_at is not None


def test_a_failed_reply_answered_again_since_lets_late_messages_resolve(core, session, now):
    failed_reply_after_an_answered_one(core, session, now)
    record(core, session, now + timedelta(minutes=6), message_id="r3")

    late = receive(core, session, now, message_id="m-late")

    lead = session.get(Lead, late.lead_id)
    assert lead.resolved_up_to_message_id == late.message_id
    assert lead.draft_due_at is None


def test_a_replacement_sent_the_same_second_counts_as_answering_again(core, session, now):
    failed_reply_after_an_answered_one(core, session, now)
    record(core, session, now + timedelta(minutes=4), message_id="r2-again")

    late = receive(core, session, now, message_id="m-late")

    lead = session.get(Lead, late.lead_id)
    assert lead.resolved_up_to_message_id == late.message_id
    assert lead.draft_due_at is None


def test_a_new_reply_closes_the_not_delivered_draft_of_a_lead_who_never_wrote(core, session, now):
    first = record(core, session, now, message_id="out-template")
    draft = make_draft(session, first.lead_id, covers=0)

    record(core, session, now + timedelta(minutes=5), message_id="out-again")

    assert draft.status == "replied_by_owner"
