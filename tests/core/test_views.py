from datetime import timedelta

import pytest

from wingman_leads.core.views import lead_view, pending_queue
from wingman_leads.db.models import Draft, Lead, Message


def make_lead(session, external_id, last_inbound_at):
    lead = Lead(channel="simulator", external_id=external_id, last_inbound_at=last_inbound_at)
    session.add(lead)
    session.flush()
    return lead


def make_draft(session, lead, created_at, status="pending", covers=1):
    draft = Draft(
        lead_id=lead.id,
        status=status,
        categories=["price"],
        reply="Tickets are ₹1500.",
        model="fake",
        prompt_version="p1",
        knowledge_version="k1",
        covers_up_to_message_id=covers,
        created_at=created_at,
    )
    session.add(draft)
    session.flush()
    return draft


def make_message(session, lead, direction, body, at, sender):
    message = Message(
        lead_id=lead.id,
        channel="simulator",
        direction=direction,
        kind="text",
        body=body,
        sender=sender,
        created_at=at,
    )
    session.add(message)
    session.flush()
    return message


# ---------------------------------------------------------------- queue


def test_queue_is_pending_drafts_oldest_first(session, now):
    a = make_lead(session, "a", now)
    b = make_lead(session, "b", now)
    newest = make_draft(session, a, now + timedelta(minutes=5))
    oldest = make_draft(session, b, now + timedelta(minutes=1))
    middle = make_draft(session, a, now + timedelta(minutes=3))
    for status in ("sent", "auto_sent", "superseded", "expired", "handled_outside"):
        make_draft(session, b, now, status=status)
    session.commit()

    assert [d.id for d in pending_queue(session)] == [oldest.id, middle.id, newest.id]


def test_queue_ties_keep_creation_order(session, now):
    lead = make_lead(session, "a", now)
    first = make_draft(session, lead, now)
    second = make_draft(session, lead, now)
    session.commit()
    assert [d.id for d in pending_queue(session)] == [first.id, second.id]


def test_empty_queue(session):
    assert pending_queue(session) == []


# ---------------------------------------------------------------- lead view


def test_lead_view_has_conversation_drafts_and_window(session, now):
    lead = make_lead(session, "a", now)
    other = make_lead(session, "b", now)
    q1 = make_message(session, lead, "in", "How much?", now, "lead")
    old = make_draft(session, lead, now + timedelta(seconds=21), status="superseded")
    q2 = make_message(session, lead, "in", "And parking?", now + timedelta(seconds=30), "lead")
    make_message(session, other, "in", "Not this lead", now, "lead")
    current = make_draft(session, lead, now + timedelta(seconds=51), covers=q2.id)
    session.commit()

    view = lead_view(session, lead.id, now=now + timedelta(minutes=1))
    assert view.lead.id == lead.id
    assert [m.id for m in view.messages] == [q1.id, q2.id]
    assert [d.id for d in view.drafts] == [old.id, current.id]
    assert view.pending_draft.id == current.id
    assert view.window_open is True


def test_lead_view_without_pending_draft(session, now):
    lead = make_lead(session, "a", now)
    make_draft(session, lead, now, status="sent")
    session.commit()
    assert lead_view(session, lead.id, now=now).pending_draft is None


def test_lead_view_window_closed(session, now):
    lead = make_lead(session, "a", now)
    session.commit()
    assert lead_view(session, lead.id, now=now + timedelta(hours=25)).window_open is False


def test_lead_view_unknown_lead(session, now):
    with pytest.raises(LookupError):
        lead_view(session, 999, now=now)
