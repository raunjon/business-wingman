from datetime import timedelta

import pytest

from wingman_leads.core.views import all_chats, lead_view, pending_queue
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


# ---------------------------------------------------------------- all chats


def test_all_chats_newest_activity_first_with_counts_and_status(session, now):
    quiet = make_lead(session, "quiet", None)
    quiet.created_at = now
    answered = make_lead(session, "answered", now)
    make_message(session, answered, "in", "Hi", now + timedelta(minutes=1), "lead")
    reply = make_message(session, answered, "out", "Hello!", now + timedelta(minutes=2), "owner")
    answered.resolved_up_to_message_id = reply.id - 1
    waiting = make_lead(session, "waiting", now)
    asked = make_message(session, waiting, "in", "Price?", now + timedelta(minutes=3), "lead")
    make_draft(session, waiting, now + timedelta(minutes=3), covers=asked.id)
    unanswered = make_lead(session, "unanswered", now)
    make_message(session, unanswered, "in", "Hello?", now + timedelta(minutes=4), "lead")
    session.commit()

    chats = all_chats(session)

    assert [c.lead.external_id for c in chats] == ["unanswered", "waiting", "answered", "quiet"]
    by_id = {c.lead.external_id: c for c in chats}
    assert by_id["answered"].message_count == 2
    assert by_id["answered"].last_message.body == "Hello!"
    assert (by_id["answered"].waiting, by_id["answered"].unanswered) == (False, False)
    assert (by_id["waiting"].waiting, by_id["waiting"].unanswered) == (True, False)
    assert (by_id["unanswered"].waiting, by_id["unanswered"].unanswered) == (False, True)
    assert by_id["quiet"].last_message is None
    assert by_id["quiet"].message_count == 0
    assert by_id["quiet"].unanswered is False


def test_all_chats_goes_by_message_time_not_arrival_order(session, now):
    # WhatsApp can deliver an older message late: it gets a higher id but keeps its own time.
    late = make_lead(session, "late", now)
    make_message(session, late, "in", "Newest", now + timedelta(minutes=10), "lead")
    make_message(session, late, "in", "Delivered late", now + timedelta(minutes=1), "lead")
    other = make_lead(session, "other", now)
    make_message(session, other, "in", "Hello", now + timedelta(minutes=5), "lead")
    session.commit()

    chats = all_chats(session)

    assert [c.lead.external_id for c in chats] == ["late", "other"]
    assert chats[0].last_message.body == "Newest"
    assert chats[0].message_count == 2


def test_all_chats_carries_what_priority_needs(session, now):
    lead = make_lead(session, "a", now)
    first = make_message(session, lead, "in", "Hi", now, "lead")
    reply = make_message(session, lead, "out", "Hello!", now + timedelta(minutes=1), "owner")
    reply.delivery_status = "failed"
    lead.resolved_up_to_message_id = first.id
    make_message(session, lead, "in", "Price?", now + timedelta(minutes=2), "lead")
    make_message(session, lead, "in", "And parking?", now + timedelta(minutes=3), "lead")
    old = make_draft(session, lead, now, status="superseded")
    current = make_draft(session, lead, now + timedelta(minutes=4))
    answered = make_lead(session, "b", now)
    q = make_message(session, answered, "in", "Hi", now, "lead")
    answered.resolved_up_to_message_id = q.id
    session.commit()

    by_id = {c.lead.external_id: c for c in all_chats(session)}

    chat = by_id["a"]
    assert chat.pending_draft.id == current.id != old.id
    assert chat.last_reply.id == reply.id
    assert chat.waiting_since == now + timedelta(minutes=2)
    assert by_id["b"].waiting_since is None
    assert by_id["b"].last_reply is None


def test_all_chats_for_some_leads_only(session, now):
    a = make_lead(session, "a", now)
    make_lead(session, "b", now)
    make_draft(session, a, now)
    session.commit()

    assert [c.lead.external_id for c in all_chats(session, lead_ids=[a.id])] == ["a"]


def test_lead_view_keeps_the_newest_messages_and_counts_the_rest(session, now):
    lead = make_lead(session, "long", now)
    for i in range(5):
        make_message(session, lead, "in", f"m{i}", now + timedelta(minutes=i), "lead")
    session.commit()

    view = lead_view(session, lead.id, now=now, limit=3)

    assert [m.body for m in view.messages] == ["m2", "m3", "m4"]
    assert view.earlier == 2
    assert lead_view(session, lead.id, now=now).earlier == 0
