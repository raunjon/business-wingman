"""A chat's categories: from its newest draft, by name, and counted across open chats."""

from datetime import timedelta
from pathlib import Path

from sqlalchemy import event
from test_views import make_draft, make_lead, make_message

from wingman_leads.core.categories import CategoryTag, tags
from wingman_leads.core.views import all_chats, open_by_category
from wingman_leads.knowledge.loader import load_knowledge

K = load_knowledge(Path(__file__).resolve().parents[2] / "examples" / "eventco")


def categorised(session, lead, at, categories, status="pending"):
    draft = make_draft(session, lead, at, status=status)
    draft.categories = categories
    return draft


# ---------------------------------------------------------------- labels


def test_one_category_by_its_name():
    assert tags(K, ["date_venue"]) == [CategoryTag("date_venue", "Date and venue")]


def test_several_categories_in_order_each_once():
    assert [t.label for t in tags(K, ["price", "safety", "price"])] == ["Price", "Safety"]


def test_sensitive_categories_are_marked():
    [safety] = tags(K, ["safety"])
    assert safety.sensitive is True


def test_no_categories_yet():
    assert tags(K, None) == []


def test_a_removed_category_shows_its_id():
    [gone] = tags(K, ["parking"])
    assert (gone.label, gone.removed) == ("parking (removed)", True)


def test_the_drafters_own_other_category_is_not_removed():
    assert tags(K, ["other"]) == [CategoryTag("other", "Other")]


def test_a_category_without_a_name_is_named_from_its_id():
    k = K.model_copy(
        update={"categories": [c.model_copy(update={"name": None}) for c in K.categories]}
    )
    assert [t.label for t in tags(k, ["is_this_for_me"])] == ["Is this for me"]


# ---------------------------------------------------------------- per chat


def test_a_chat_takes_its_newest_drafts_categories(session, now):
    lead = make_lead(session, "a", now)
    categorised(session, lead, now, ["price"], status="sent")
    categorised(session, lead, now + timedelta(minutes=1), ["safety", "logistics"], "superseded")
    fresh = make_lead(session, "b", now)
    make_message(session, fresh, "in", "Hi", now, "lead")
    session.commit()

    by_id = {c.lead.external_id: c for c in all_chats(session)}

    assert by_id["a"].categories == ["safety", "logistics"]
    assert by_id["b"].categories is None


# ---------------------------------------------------------------- counts


def test_open_chats_counted_per_category_largest_first(session, now):
    # Two waiting chats about price, one also about safety; one unanswered about safety.
    for name, categories in (("a", ["price", "safety"]), ("b", ["price"])):
        lead = make_lead(session, name, now)
        q = make_message(session, lead, "in", "?", now, "lead")
        categorised(session, lead, now, categories).covers_up_to_message_id = q.id
    unanswered = make_lead(session, "c", now)
    first = make_message(session, unanswered, "in", "?", now, "lead")
    categorised(session, unanswered, now, ["safety"], status="sent")
    unanswered.resolved_up_to_message_id = first.id
    make_message(session, unanswered, "in", "And?", now + timedelta(minutes=1), "lead")
    # Answered chats don't count, nor do open chats with no draft yet.
    answered = make_lead(session, "d", now)
    q = make_message(session, answered, "in", "?", now, "lead")
    categorised(session, answered, now, ["logistics"], status="sent")
    answered.resolved_up_to_message_id = q.id
    fresh = make_lead(session, "e", now)
    make_message(session, fresh, "in", "Hi", now, "lead")
    session.commit()

    assert open_by_category(session) == {"price": 2, "safety": 2}
    assert list(open_by_category(session)) == ["price", "safety"]


def test_counting_is_one_query(session, now):
    for i in range(30):
        lead = make_lead(session, f"lead-{i}", now)
        make_message(session, lead, "in", "?", now, "lead")
        categorised(session, lead, now, ["price"])
    session.commit()

    statements = []
    engine = session.get_bind()
    listen = lambda *args: statements.append(args[2])  # noqa: E731
    event.listen(engine, "before_cursor_execute", listen)
    try:
        assert open_by_category(session) == {"price": 30}
    finally:
        event.remove(engine, "before_cursor_execute", listen)
    assert len(statements) == 1


def test_no_open_chats_counts_nothing(session):
    assert open_by_category(session) == {}
