"""How long Wingman waits after a lead's last message before drafting: the owner's choice on the
Settings page, else `debounce_seconds` from the knowledge's settings.yaml."""

from datetime import timedelta

import pytest

from wingman_leads.core.messaging import MessagingCore
from wingman_leads.core.reply_wait import (
    MAX_SECONDS,
    ReplyWait,
    clear_wait,
    current_wait,
    save_wait,
)
from wingman_leads.db.models import Lead

KNOWLEDGE_SECONDS = 20


def test_without_a_choice_the_knowledge_value_applies(session):
    assert current_wait(session, KNOWLEDGE_SECONDS) == ReplyWait(
        seconds=20, from_settings_page=False
    )


def test_a_saved_wait_overrides_the_knowledge_value(session, now):
    assert save_wait(session, "45", now=now) == 45

    assert current_wait(session, KNOWLEDGE_SECONDS) == ReplyWait(
        seconds=45, from_settings_page=True
    )


def test_saving_again_replaces_the_choice(session, now):
    save_wait(session, "45", now=now)
    save_wait(session, " 0 ", now=now + timedelta(minutes=1))

    assert current_wait(session, KNOWLEDGE_SECONDS) == ReplyWait(seconds=0, from_settings_page=True)


def test_clearing_goes_back_to_the_knowledge_value(session, now):
    save_wait(session, "45", now=now)

    clear_wait(session)

    assert current_wait(session, KNOWLEDGE_SECONDS) == ReplyWait(
        seconds=20, from_settings_page=False
    )
    clear_wait(session)  # nothing stored: still fine


@pytest.mark.parametrize("raw", ["", "abc", "4.5", "-1", str(MAX_SECONDS + 1), "1e3"])
def test_only_whole_seconds_in_range_can_be_saved(session, now, raw):
    with pytest.raises(ValueError, match="whole number of seconds"):
        save_wait(session, raw, now=now)

    assert current_wait(session, KNOWLEDGE_SECONDS).from_settings_page is False


def test_the_limits_themselves_can_be_saved(session, now):
    assert save_wait(session, "0", now=now) == 0
    assert save_wait(session, str(MAX_SECONDS), now=now) == MAX_SECONDS


# The messaging core schedules the draft with it.


def receive(session, core, received_at, n=1):
    result = core.receive_inbound(
        session,
        channel="simulator",
        external_lead_id="lead-1",
        external_message_id=f"m{n}",
        kind="text",
        body="How much?",
        received_at=received_at,
    )
    session.commit()
    return session.get(Lead, result.lead_id)


def test_the_core_uses_the_knowledge_value_without_a_choice(session, now):
    core = MessagingCore({"simulator": object()}, lambda: KNOWLEDGE_SECONDS)

    lead = receive(session, core, now)

    assert lead.draft_due_at == now + timedelta(seconds=20)


def test_the_core_uses_the_saved_wait_for_the_next_message(session, now):
    core = MessagingCore({"simulator": object()}, lambda: KNOWLEDGE_SECONDS)
    save_wait(session, "90", now=now)

    lead = receive(session, core, now)

    assert lead.draft_due_at == now + timedelta(seconds=90)
