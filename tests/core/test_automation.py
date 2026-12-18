from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from wingman_leads.core.automation import category_stats, set_mode
from wingman_leads.db.models import CategorySetting, Draft, Lead
from wingman_leads.knowledge.loader import load_knowledge

EVENTCO = Path(__file__).parents[2] / "examples" / "eventco"


@pytest.fixture(scope="module")
def k():
    return load_knowledge(EVENTCO)


@pytest.fixture
def lead(session, now):
    lead = Lead(channel="simulator", external_id="lead-1", last_inbound_at=now)
    session.add(lead)
    session.commit()
    return lead


def add_drafts(session, lead, now, status, n, categories=("price",)):
    for i in range(n):
        session.add(
            Draft(
                lead_id=lead.id,
                status=status,
                categories=list(categories),
                reply="Tickets are ₹1500.",
                model="fake",
                prompt_version="p1",
                knowledge_version="k1",
                covers_up_to_message_id=1,
                created_at=now + timedelta(seconds=i),
            )
        )
    session.commit()


def stats_for(session, k, category_id, **kwargs):
    return next(s for s in category_stats(session, k, **kwargs) if s.category_id == category_id)


# ---------------------------------------------------------------- stats


def test_one_row_per_category_in_knowledge_order(session, k):
    rows = category_stats(session, k)
    assert [r.category_id for r in rows] == [c.id for c in k.categories]
    assert {r.category_id for r in rows if r.sensitive} == {
        "safety",
        "is_this_for_me",
        "complaint",
    }


def test_no_drafts_means_no_rate(session, k):
    price = stats_for(session, k, "price")
    assert price.mode == "approval"
    assert price.decided == 0
    assert price.unedited_rate is None
    assert price.ready_for_auto is False


def test_stats_count_each_outcome(session, k, lead, now):
    add_drafts(session, lead, now, "sent", 5)
    add_drafts(session, lead, now, "sent_edited", 2)
    add_drafts(session, lead, now, "replied_by_owner", 2)
    add_drafts(session, lead, now, "handled_outside", 1)
    # Not decisions by the owner on a draft's quality: never counted.
    for status in ("pending", "auto_sent", "superseded", "expired"):
        add_drafts(session, lead, now, status, 3)

    price = stats_for(session, k, "price")
    assert (price.sent_unedited, price.sent_edited) == (5, 2)
    assert (price.replied_myself, price.handled_outside) == (2, 1)
    assert price.decided == 10
    assert price.unedited_rate == pytest.approx(0.5)


def test_draft_counts_once_in_each_of_its_categories(session, k, lead, now):
    add_drafts(session, lead, now, "sent", 1, categories=("price", "logistics"))
    add_drafts(session, lead, now, "sent", 1, categories=("price", "price"))
    add_drafts(session, lead, now, "sent", 1, categories=("made_up",))

    assert stats_for(session, k, "price").decided == 2
    assert stats_for(session, k, "logistics").decided == 1
    assert "made_up" not in {r.category_id for r in category_stats(session, k)}


def test_19_decided_is_not_ready(session, k, lead, now):
    add_drafts(session, lead, now, "sent", 19)
    price = stats_for(session, k, "price")
    assert price.unedited_rate == 1.0
    assert price.ready_for_auto is False


def test_20_decided_at_90_percent_is_ready(session, k, lead, now):
    add_drafts(session, lead, now, "sent", 18)
    add_drafts(session, lead, now, "sent_edited", 1)
    add_drafts(session, lead, now, "replied_by_owner", 1)
    price = stats_for(session, k, "price")
    assert price.decided == 20
    assert price.unedited_rate == pytest.approx(0.9)
    assert price.ready_for_auto is True


def test_20_decided_below_90_percent_is_not_ready(session, k, lead, now):
    add_drafts(session, lead, now, "sent", 17)
    add_drafts(session, lead, now, "sent_edited", 3)
    assert stats_for(session, k, "price").ready_for_auto is False


def test_thresholds_are_configurable(session, k, lead, now):
    add_drafts(session, lead, now, "sent", 4)
    add_drafts(session, lead, now, "sent_edited", 1)
    price = stats_for(session, k, "price", min_decided=5, min_unedited_rate=0.8)
    assert price.ready_for_auto is True
    assert stats_for(session, k, "price", min_decided=6).ready_for_auto is False


def test_sensitive_category_is_never_ready(session, k, lead, now):
    add_drafts(session, lead, now, "sent", 30, categories=("complaint",))
    complaint = stats_for(session, k, "complaint")
    assert complaint.decided == 30
    assert complaint.ready_for_auto is False


def test_already_auto_is_not_offered_again(session, k, lead, now):
    add_drafts(session, lead, now, "sent", 20)
    set_mode(session, "price", "auto", k=k, now=now)
    price = stats_for(session, k, "price")
    assert price.mode == "auto"
    assert price.ready_for_auto is False


def test_sensitive_category_left_on_auto_reports_approval(session, k, now):
    # A category marked sensitive after it was switched on: routing never auto-sends it.
    session.add(CategorySetting(category_id="complaint", mode="auto", changed_at=now))
    session.commit()
    assert stats_for(session, k, "complaint").mode == "approval"


# ---------------------------------------------------------------- modes


def mode_row(session, category_id):
    return session.scalar(select(CategorySetting).where(CategorySetting.category_id == category_id))


def test_set_mode_switches_both_ways(session, k, now):
    set_mode(session, "price", "auto", k=k, now=now)
    assert mode_row(session, "price").mode == "auto"
    later = now + timedelta(hours=1)
    set_mode(session, "price", "approval", k=k, now=later)
    row = mode_row(session, "price")
    assert row.mode == "approval"
    assert row.changed_at == later


def test_cannot_automate_sensitive(session, k, now):
    with pytest.raises(ValueError, match="sensitive"):
        set_mode(session, "complaint", "auto", k=k, now=now)
    assert mode_row(session, "complaint") is None


def test_sensitive_can_be_set_back_to_approval(session, k, now):
    session.add(CategorySetting(category_id="complaint", mode="auto", changed_at=now))
    session.commit()
    set_mode(session, "complaint", "approval", k=k, now=now)
    assert mode_row(session, "complaint").mode == "approval"


def test_unknown_category_refused(session, k, now):
    with pytest.raises(ValueError, match="made_up"):
        set_mode(session, "made_up", "auto", k=k, now=now)
    assert session.scalars(select(CategorySetting)).all() == []


def test_unknown_mode_refused(session, k, now):
    with pytest.raises(ValueError, match="mode"):
        set_mode(session, "price", "sometimes", k=k, now=now)  # type: ignore[arg-type]
    assert mode_row(session, "price") is None
