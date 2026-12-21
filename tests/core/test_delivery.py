from datetime import timedelta

import pytest
from sqlalchemy import select, update

from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.core.actions import handled_outside
from wingman_leads.core.delivery import (
    REPORT_TTL,
    apply_waiting_reports,
    needs_answer_again,
    record_status,
)
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.db.models import DeliveryReport, Draft, Lead, Message

CHANNEL = "whatsapp_cloud"


class ReportingChannel:
    """Like the Cloud API: a send is only `sent` until the channel reports more."""

    name = CHANNEL
    reports_delivery = True

    def __init__(self):
        self.count = 0

    def send_text(self, to: str, text: str) -> str:
        self.count += 1
        return f"wamid.{self.count}"


@pytest.fixture
def core():
    return MessagingCore({CHANNEL: ReportingChannel(), "simulator": SimulatorChannel()}, lambda: 20)


def lead_with_reply(core, session, now, channel=CHANNEL) -> tuple[Lead, Message]:
    result = core.receive_inbound(
        session,
        channel=channel,
        external_lead_id="919812345678",
        external_message_id=f"{channel}-in-1",
        kind="text",
        body="How much?",
        received_at=now,
        display_name="Asha",
    )
    message_id = core.send_text(
        session, lead_id=result.lead_id, text="₹1500.", sender="owner", now=now
    )
    return session.get(Lead, result.lead_id), session.get(Message, message_id)


def status(session, wamid, value, at, code=None, error=None):
    return record_status(
        session,
        channel=CHANNEL,
        external_message_id=wamid,
        status=value,
        at=at,
        error_code=code,
        error=error,
        received_at=at,
    )


def test_a_reporting_channel_starts_at_sent(core, session, now):
    _, message = lead_with_reply(core, session, now)

    assert message.delivery_status == "sent"
    assert message.delivery_status_at == now


def test_simulator_messages_count_as_delivered(core, session, now):
    _, message = lead_with_reply(core, session, now, channel="simulator")

    assert message.delivery_status == "delivered"


def test_inbound_messages_have_no_delivery_status(core, session, now):
    lead_with_reply(core, session, now)

    inbound = session.scalars(select(Message).where(Message.direction == "in")).one()
    assert inbound.delivery_status is None


def test_statuses_move_forward_in_order(core, session, now):
    _, message = lead_with_reply(core, session, now)

    status(session, "wamid.1", "delivered", now + timedelta(seconds=2))
    assert message.delivery_status == "delivered"
    status(session, "wamid.1", "read", now + timedelta(seconds=9))
    assert message.delivery_status == "read"
    assert message.delivery_status_at == now + timedelta(seconds=9)


def test_out_of_order_statuses_never_move_back(core, session, now):
    _, message = lead_with_reply(core, session, now)

    status(session, "wamid.1", "read", now + timedelta(seconds=9))
    status(session, "wamid.1", "delivered", now + timedelta(seconds=2))
    status(session, "wamid.1", "sent", now + timedelta(seconds=1))

    assert message.delivery_status == "read"
    assert message.delivery_status_at == now + timedelta(seconds=9)


def test_failed_after_delivered_wins(core, session, now):
    _, message = lead_with_reply(core, session, now)
    status(session, "wamid.1", "delivered", now + timedelta(seconds=2))

    newly_failed = status(
        session, "wamid.1", "failed", now + timedelta(seconds=3), 131026, "Message undeliverable"
    )

    assert newly_failed is message
    assert message.delivery_status == "failed"
    assert message.delivery_error_code == 131026
    assert message.delivery_error == "Message undeliverable"


def test_nothing_moves_a_failed_message(core, session, now):
    _, message = lead_with_reply(core, session, now)
    status(session, "wamid.1", "failed", now, 131026, "Message undeliverable")

    assert status(session, "wamid.1", "read", now + timedelta(seconds=5)) is None
    # A repeated failure is not a new failure: the owner hears about it once.
    assert status(session, "wamid.1", "failed", now, 131026, "Message undeliverable") is None
    assert message.delivery_status == "failed"


def test_a_repeated_status_changes_nothing(core, session, now):
    _, message = lead_with_reply(core, session, now)
    status(session, "wamid.1", "delivered", now + timedelta(seconds=2))

    assert status(session, "wamid.1", "delivered", now + timedelta(seconds=7)) is None
    assert message.delivery_status_at == now + timedelta(seconds=2)


def committed_elsewhere(session, **values):
    """Another request's committed change, which this session's loaded objects don't see."""
    session.execute(
        update(Message)
        .where(Message.external_id == "wamid.1")
        .values(**values)
        .execution_options(synchronize_session=False)
    )


def test_a_newer_status_committed_meanwhile_is_not_overwritten(core, session, now):
    _, message = lead_with_reply(core, session, now)
    committed_elsewhere(session, delivery_status="read", delivery_status_at=now)

    status(session, "wamid.1", "delivered", now + timedelta(seconds=2))

    session.expire_all()
    assert message.delivery_status == "read"


def test_a_failure_committed_meanwhile_is_reported_only_once(core, session, now):
    _, message = lead_with_reply(core, session, now)
    committed_elsewhere(session, delivery_status="failed", delivery_error_code=131026)

    assert status(session, "wamid.1", "failed", now, 131026, "Message undeliverable") is None
    assert status(session, "wamid.1", "delivered", now) is None
    session.expire_all()
    assert message.delivery_status == "failed"


def test_unknown_statuses_are_ignored(core, session, now):
    _, message = lead_with_reply(core, session, now)

    assert status(session, "wamid.1", "deleted", now) is None
    assert message.delivery_status == "sent"
    assert session.scalars(select(DeliveryReport)).all() == []


# ---------------------------------------------------------------- reports before their message


def waiting(session, at):
    return apply_waiting_reports(session, now=at, knowledge_version="kv")


def test_a_report_for_a_message_not_stored_yet_waits(core, session, now):
    assert status(session, "wamid.1", "failed", now, 131026, "Message undeliverable") is None

    [report] = session.scalars(select(DeliveryReport)).all()
    assert (report.external_message_id, report.status) == ("wamid.1", "failed")


def test_waiting_reports_apply_once_the_send_is_stored(core, session, now):
    # Meta reported before the sending transaction committed.
    status(session, "wamid.1", "delivered", now + timedelta(seconds=1))
    status(session, "wamid.1", "failed", now + timedelta(seconds=2), 131026, "Undeliverable")
    lead, message = lead_with_reply(core, session, now)

    failures = apply_waiting_reports(
        session, now=now + timedelta(seconds=3), knowledge_version="kv"
    )

    assert message.delivery_status == "failed"
    assert [(f.lead_id, f.lead_name) for f in failures] == [(lead.id, "Asha")]
    assert session.scalars(select(DeliveryReport)).all() == []
    [draft] = session.scalars(select(Draft)).all()
    assert draft.needs_human_reason == "reply not delivered"


def test_reports_nobody_claims_are_dropped_after_a_while(core, session, now):
    status(session, "wamid.sent-outside-wingman", "failed", now, 131026, "x")

    assert (
        apply_waiting_reports(session, now=now + timedelta(minutes=1), knowledge_version="kv") == []
    )
    assert len(session.scalars(select(DeliveryReport)).all()) == 1
    apply_waiting_reports(
        session, now=now + REPORT_TTL + timedelta(seconds=1), knowledge_version="kv"
    )
    assert session.scalars(select(DeliveryReport)).all() == []


def test_status_for_an_inbound_message_is_ignored(core, session, now):
    lead_with_reply(core, session, now)

    assert status(session, f"{CHANNEL}-in-1", "failed", now, 131026, "x") is None


def test_meta_error_text_is_kept_short(core, session, now):
    _, message = lead_with_reply(core, session, now)

    status(session, "wamid.1", "failed", now, 131000, "x" * 5000)

    assert len(message.delivery_error) <= 500


# ---------------------------------------------------------------- answering again


def test_a_failed_reply_puts_the_lead_back_in_the_waiting_list(core, session, now):
    lead, message = lead_with_reply(core, session, now)
    later = now + timedelta(minutes=1)

    draft = needs_answer_again(
        session,
        message,
        "This number can't receive the message.",
        now=later,
        knowledge_version="kv1",
    )

    assert draft.status == "pending"
    assert draft.lead_id == lead.id
    assert draft.reply == ""  # nothing to re-send blindly: the owner writes again
    assert draft.send_error == (
        "Your reply didn't reach Asha. This number can't receive the message."
    )
    assert draft.needs_human
    assert draft.needs_human_reason == "reply not delivered"
    assert draft.created_at == later
    inbound = session.scalars(select(Message).where(Message.direction == "in")).one()
    assert draft.covers_up_to_message_id == inbound.id


def test_a_pending_draft_carries_the_warning_instead_of_a_second_one(core, session, now):
    lead, message = lead_with_reply(core, session, now)
    # The lead wrote again, and a draft for that is already waiting.
    session.add(
        Draft(
            lead_id=lead.id,
            reply="See you there!",
            model="m",
            prompt_version="p",
            knowledge_version="kv1",
            covers_up_to_message_id=message.id,
            created_at=now,
        )
    )
    session.flush()

    draft = needs_answer_again(session, message, "Wait a minute.", now=now, knowledge_version="kv1")

    assert session.scalars(select(Draft)).all() == [draft]
    assert draft.reply == "See you there!"
    assert draft.send_error.startswith("Your reply didn't reach Asha.")


def test_a_lead_without_a_name_is_not_named_by_number(core, session, now):
    lead, message = lead_with_reply(core, session, now)
    lead.display_name = None

    draft = needs_answer_again(session, message, "Gone.", now=now, knowledge_version="kv1")

    assert draft.send_error == "Your reply didn't reach the lead. Gone."
    assert "919812345678" not in draft.send_error


def test_a_later_reply_means_the_lead_is_not_reopened(core, session, now):
    lead, message = lead_with_reply(core, session, now)
    core.send_text(session, lead_id=lead.id, text="Sorry, ₹1500.", sender="owner", now=now)

    assert needs_answer_again(session, message, "Gone.", now=now, knowledge_version="kv") is None
    assert session.scalars(select(Draft)).all() == []


def test_a_later_failed_reply_does_not_count_as_an_answer(core, session, now):
    lead, message = lead_with_reply(core, session, now)
    core.send_text(session, lead_id=lead.id, text="Sorry, ₹1500.", sender="owner", now=now)
    status(session, "wamid.2", "failed", now, 131026, "x")

    assert needs_answer_again(session, message, "Gone.", now=now, knowledge_version="kv")


def test_an_older_reply_recorded_late_does_not_count_as_an_answer(core, session, now):
    lead, message = lead_with_reply(core, session, now)
    core.record_outbound(
        session,
        channel=CHANNEL,
        external_lead_id="919812345678",
        external_message_id="older-out",
        text="Hi Asha!",
        sent_at=now - timedelta(minutes=2),
    )

    assert needs_answer_again(session, message, "Gone.", now=now, knowledge_version="kv")


def test_handled_outside_since_means_the_lead_is_not_reopened(core, session, now):
    lead, message = lead_with_reply(core, session, now)
    handled_outside(session, lead.id, now=now + timedelta(minutes=1))

    later = now + timedelta(minutes=2)
    assert needs_answer_again(session, message, "Gone.", now=later, knowledge_version="kv") is None
