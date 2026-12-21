"""Filtering, searching and paging chats in the database (`all_chats` with filters)."""

from datetime import timedelta
from pathlib import Path

import pytest
from test_views import make_draft, make_lead, make_message

from wingman_leads.core import priority
from wingman_leads.core.views import ChatFilter, all_chats, count_chats
from wingman_leads.knowledge.loader import load_knowledge

K = load_knowledge(Path(__file__).resolve().parents[2] / "examples" / "eventco")


@pytest.fixture
def chats(session, now):
    """A spread of chats, newest activity first: f, d, c, b, a, e.

    a: answered (price).  b: waiting, plain (price).  c: waiting, sensitive (safety).
    d: unanswered, no draft.  e: unanswered, its window closed.  f: waiting on WhatsApp with a
    failed fact check (date_venue), named Farah, who wrote "Parking PLEASE".
    Priority: high c, f; normal b, d; low a, e.
    """

    def lead(name, ago, *, channel="simulator", display=None, body=None):
        row = make_lead(session, f"+91-{name}", now - ago)
        row.channel = channel
        row.display_name = display or name
        q = make_message(session, row, "in", body or f"question from {name}", now - ago, "lead")
        return row, q

    def drafted(row, q, categories, status="pending"):
        draft = make_draft(session, row, q.created_at, status=status, covers=q.id)
        draft.categories = categories
        return draft

    a, qa = lead("a", timedelta(minutes=50))
    drafted(a, qa, ["price"], status="sent")
    a.resolved_up_to_message_id = qa.id
    b, qb = lead("b", timedelta(minutes=40))
    drafted(b, qb, ["price"])
    c, qc = lead("c", timedelta(minutes=30))
    drafted(c, qc, ["safety"])
    lead("d", timedelta(minutes=10))
    lead("e", timedelta(hours=30))
    f, qf = lead(
        "f", timedelta(minutes=5), channel="whatsapp_cloud", display="Farah", body="Parking PLEASE"
    )
    drafted(f, qf, ["date_venue"]).check_failures = [
        {"code": "date_mismatch", "detail": "Sunday isn't a date given"}
    ]
    session.commit()
    return now


def names(chats):
    return [c.lead.display_name for c in chats]


def test_no_filter_lists_every_chat_newest_first(session, chats):
    assert names(all_chats(session)) == ["Farah", "d", "c", "b", "a", "e"]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("open", ["Farah", "d", "c", "b", "e"]),
        ("waiting", ["Farah", "c", "b"]),
        ("unanswered", ["d", "e"]),
        ("answered", ["a"]),
    ],
)
def test_status(session, chats, status, expected):
    assert names(all_chats(session, filters=ChatFilter(status=status))) == expected


def test_category(session, chats):
    assert names(all_chats(session, filters=ChatFilter(category="price"))) == ["b", "a"]
    assert names(all_chats(session, filters=ChatFilter(category="safety"))) == ["c"]


def test_category_matches_whole_ids_only(session, chats):
    assert all_chats(session, filters=ChatFilter(category="pric")) == []
    assert all_chats(session, filters=ChatFilter(category="date%")) == []


def test_category_ids_keep_their_case(session, chats, now):
    # Ids differ only in case: "Safety" is not the sensitive "safety".
    lead = make_lead(session, "+91-g", now - timedelta(minutes=5))
    lead.display_name = "g"
    q = make_message(session, lead, "in", "?", now - timedelta(minutes=5), "lead")
    make_draft(session, lead, q.created_at, covers=q.id).categories = ["Safety"]
    session.commit()

    assert names(all_chats(session, filters=ChatFilter(category="safety"))) == ["c"]
    high = all_chats(session, filters=ChatFilter(priority="high"), rules=priority.rules(K, now))
    assert "g" not in names(high)


def test_channel(session, chats):
    assert names(all_chats(session, filters=ChatFilter(channel="whatsapp_cloud"))) == ["Farah"]


@pytest.mark.parametrize(
    ("q", "expected"),
    [
        ("FARAH", ["Farah"]),
        ("parking please", ["Farah"]),
        ("Question From D", ["d"]),
        ("+91-c", ["c"]),
        ("  farah ", ["Farah"]),
    ],
)
def test_search_by_name_message_or_number_ignoring_case(session, chats, q, expected):
    assert names(all_chats(session, filters=ChatFilter(q=q))) == expected


@pytest.mark.parametrize("q", ["JOSÉ", "josé", "ÉLODIE", "élodie"])
def test_search_ignores_case_beyond_ascii(session, chats, now, q):
    for name, said in (("José", "Hola"), ("Hi", "Élodie here")):
        row = make_lead(session, f"+33-{name}", now)
        row.display_name = name
        make_message(session, row, "in", said, now, "lead")
    session.commit()

    expected = ["José"] if "jos" in q.lower() else ["Hi"]
    assert names(all_chats(session, filters=ChatFilter(q=q))) == expected


def test_search_treats_wildcards_as_text(session, chats):
    assert all_chats(session, filters=ChatFilter(q="%")) == []


def test_filters_combine(session, chats):
    both = ChatFilter(status="waiting", category="price")
    assert names(all_chats(session, filters=both)) == ["b"]
    nothing = ChatFilter(status="answered", channel="whatsapp_cloud")
    assert all_chats(session, filters=nothing) == []


@pytest.mark.parametrize("level", ["high", "normal", "low"])
def test_priority_filter_agrees_with_chat_priority(session, chats, level):
    now = chats
    rules = priority.rules(K, now)
    expected = [
        c.lead.display_name
        for c in all_chats(session)
        if priority.chat_priority(c, k=K, now=now).level == level
    ]
    found = names(all_chats(session, filters=ChatFilter(priority=level), rules=rules))
    assert found == expected
    assert found  # every level is represented in the fixture


def test_priority_filter_needs_rules(session, chats):
    with pytest.raises(ValueError):
        all_chats(session, filters=ChatFilter(priority="high"))


def test_pages_and_count(session, chats):
    filters = ChatFilter(status="open")
    first = all_chats(session, filters=filters, page=1, per_page=2)
    second = all_chats(session, filters=filters, page=2, per_page=2)
    third = all_chats(session, filters=filters, page=3, per_page=2)

    assert (names(first), names(second), names(third)) == (["Farah", "d"], ["c", "b"], ["e"])
    assert count_chats(session, filters=filters) == 5
    assert count_chats(session) == 6


def test_priority_filter_agrees_on_every_rule(session, now):
    """One chat per rule (and a few that only nearly meet one), filtered in SQL and worked out
    in Python: both must put each chat at the same level."""

    def waiting(name, ago=timedelta(minutes=5), window_from=None, **draft_fields):
        # `window_from` sets only when the 24-hour window started, apart from the wait.
        row = make_lead(session, name, now - (window_from or ago))
        q = make_message(session, row, "in", "?", now - ago, "lead")
        draft = make_draft(session, row, now - ago, covers=q.id)
        for key, value in draft_fields.items():
            setattr(draft, key, value)
        return row

    waiting("window-closing", window_from=timedelta(hours=21))
    waiting("window-not-yet", window_from=timedelta(hours=19))
    waiting("routing-only", check_failures=[{"code": "unknown_category", "detail": "x"}])
    waiting("needs-human", needs_human=True)
    waiting("send-error", send_error="WhatsApp refused it")
    waiting("blank-send-error", send_error="")
    waiting("slow", ago=timedelta(minutes=61))
    waiting("not-slow", ago=timedelta(minutes=59))
    undelivered = make_lead(session, "undelivered", now - timedelta(minutes=5))
    make_message(session, undelivered, "in", "Hi", now - timedelta(minutes=9), "lead")
    reply = make_message(session, undelivered, "out", "Hello", now - timedelta(minutes=8), "owner")
    reply.delivery_status = "failed"
    make_message(session, undelivered, "in", "?", now - timedelta(minutes=5), "lead")
    undelivered.resolved_up_to_message_id = reply.id - 1
    session.commit()

    rules = priority.rules(K, now)
    for level in ("high", "normal", "low"):
        expected = {
            c.lead.external_id
            for c in all_chats(session)
            if priority.chat_priority(c, k=K, now=now).level == level
        }
        found = {
            c.lead.external_id
            for c in all_chats(session, filters=ChatFilter(priority=level), rules=rules)
        }
        assert found == expected, level
    high = {
        c.lead.external_id
        for c in all_chats(session, filters=ChatFilter(priority="high"), rules=rules)
    }
    assert high == {"window-closing", "needs-human", "send-error", "slow", "undelivered"}
