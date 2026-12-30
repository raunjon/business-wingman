from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from wingman_leads.db.models import CategorySetting, Draft, Lead, Message


def make_lead(session, external_id="a", channel="simulator"):
    lead = Lead(channel=channel, external_id=external_id)
    session.add(lead)
    session.flush()
    return lead


def make_draft(lead, **overrides):
    fields = dict(
        lead_id=lead.id,
        status="pending",
        categories=["pricing", "dates"],
        reply="The next event is on 20 December and costs ₹1500.",
        citations=["offering:ev1", "faq:refunds"],
        needs_human=False,
        needs_human_reason="",
        check_failures=[{"code": "amount_unknown", "detail": "₹999 is not in the knowledge"}],
        model="claude-opus-5-5",
        prompt_version="p1",
        knowledge_version="k1",
        input_tokens=1200,
        output_tokens=80,
        cache_read_tokens=1000,
        cache_write_tokens=0,
        covers_up_to_message_id=1,
    )
    fields.update(overrides)
    return Draft(**fields)


def test_lead_unique_per_channel(session):
    make_lead(session, "a", "simulator")
    make_lead(session, "a", "whatsapp")  # same contact on another channel is a different lead

    session.add(Lead(channel="simulator", external_id="a"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_lead_defaults(session):
    lead = make_lead(session)

    assert lead.source == "live"
    assert lead.created_at.tzinfo is not None
    assert lead.draft_due_at is None
    assert lead.resolved_up_to_message_id is None


def test_message_external_id_unique_per_channel(session):
    lead = make_lead(session)
    session.add(
        Message(
            lead_id=lead.id,
            channel="simulator",
            external_id="m1",
            direction="in",
            kind="text",
            body="hi",
            sender="lead",
        )
    )
    session.flush()

    session.add(
        Message(
            lead_id=lead.id,
            channel="simulator",
            external_id="m1",
            direction="in",
            kind="text",
            body="hi again",
            sender="lead",
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


def test_messages_without_external_id_are_not_unique(session):
    lead = make_lead(session)
    for body in ("one", "two"):
        session.add(
            Message(
                lead_id=lead.id,
                channel="simulator",
                direction="out",
                kind="text",
                body=body,
                sender="owner",
            )
        )
    session.flush()

    assert len(session.scalars(select(Message)).all()) == 2


def test_invalid_status_rejected(session):
    lead = make_lead(session)
    session.add(make_draft(lead, status="maybe"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_draft_json_roundtrip(session):
    lead = make_lead(session)
    draft = make_draft(lead)
    session.add(draft)
    session.commit()
    draft_id = draft.id
    session.expunge_all()

    loaded = session.get(Draft, draft_id)

    assert loaded.categories == ["pricing", "dates"]
    assert loaded.citations == ["offering:ev1", "faq:refunds"]
    assert loaded.check_failures == [
        {"code": "amount_unknown", "detail": "₹999 is not in the knowledge"}
    ]
    assert loaded.lead.external_id == "a"


def test_timestamps_come_back_as_utc(session):
    ist = timezone(timedelta(hours=5, minutes=30))
    lead = make_lead(session)
    lead.draft_due_at = datetime(2026, 12, 16, 15, 30, tzinfo=ist)
    session.commit()
    session.expunge_all()

    loaded = session.get(Lead, lead.id)

    assert loaded.draft_due_at == datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    assert loaded.draft_due_at.tzinfo == UTC


def test_naive_timestamp_rejected(session):
    lead = make_lead(session)
    lead.last_inbound_at = datetime(2026, 12, 16, 10, 0)
    with pytest.raises(Exception, match="timezone"):
        session.flush()


def test_category_setting(session, now):
    session.add(CategorySetting(category_id="pricing", mode="auto", changed_at=now))
    session.commit()
    session.expunge_all()

    assert session.get(CategorySetting, (1, "pricing")).mode == "auto"


def test_delete_lead_with_message_linked_to_draft(session):
    lead = make_lead(session)
    inbound = Message(
        lead_id=lead.id, channel="simulator", direction="in", kind="text", body="hi", sender="lead"
    )
    session.add(inbound)
    session.flush()
    draft = make_draft(lead, status="sent", covers_up_to_message_id=inbound.id)
    session.add(draft)
    session.flush()
    session.add(
        Message(
            lead_id=lead.id,
            channel="simulator",
            direction="out",
            kind="text",
            body=draft.reply,
            sender="assistant",
            draft_id=draft.id,
        )
    )
    session.commit()
    session.expunge_all()

    session.delete(session.get(Lead, lead.id))
    session.commit()

    assert session.scalars(select(Message)).all() == []
    assert session.scalars(select(Draft)).all() == []
