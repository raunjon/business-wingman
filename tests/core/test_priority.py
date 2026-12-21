"""Chat priority: high, normal or low, with every reason that applied, from stored facts only."""

from datetime import UTC, datetime, timedelta

from wingman_leads.core.priority import chat_priority
from wingman_leads.core.views import ChatSummary
from wingman_leads.db.models import Draft, Lead, Message
from wingman_leads.knowledge.models import (
    BusinessSettings,
    Category,
    Knowledge,
    PrioritySettings,
)

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)


def knowledge(**priority) -> Knowledge:
    return Knowledge(
        settings=BusinessSettings(
            name="EventCo",
            timezone="Asia/Kolkata",
            currency="INR",
            currency_symbols=["₹"],
            bot_disclosure="Hi",
            priority=PrioritySettings(**priority),
        ),
        business=[],
        offerings=[],
        faqs=[],
        policies=[],
        categories=[
            Category(id="price", description="Prices"),
            Category(id="refunds", description="Refunds", sensitive=True),
        ],
        version="k1",
    )


K = knowledge()


def draft(**fields) -> Draft:
    values = dict(
        status="pending",
        categories=["price"],
        reply="Tickets are ₹1500.",
        needs_human=False,
        needs_human_reason="",
        check_failures=[],
        send_error=None,
        created_at=NOW - timedelta(minutes=5),
    )
    values.update(fields)
    return Draft(**values)


def chat(
    *,
    pending: Draft | None = None,
    unanswered: bool = False,
    last_inbound_ago: timedelta | None = timedelta(minutes=10),
    waiting_for: timedelta | None = timedelta(minutes=10),
    last_reply: Message | None = None,
    handled_at: datetime | None = None,
) -> ChatSummary:
    lead = Lead(
        channel="simulator",
        external_id="lead-1",
        last_inbound_at=NOW - last_inbound_ago if last_inbound_ago is not None else None,
        handled_at=handled_at,
        created_at=NOW - timedelta(days=1),
    )
    is_open = pending is not None or unanswered
    return ChatSummary(
        lead=lead,
        last_message=last_reply,
        message_count=1,
        waiting=pending is not None,
        unanswered=pending is None and unanswered,
        pending_draft=pending,
        last_reply=last_reply,
        waiting_since=NOW - waiting_for if is_open and waiting_for is not None else None,
    )


def reply(status: str | None) -> Message:
    return Message(
        direction="out",
        kind="text",
        body="Hello!",
        sender="owner",
        delivery_status=status,
        created_at=NOW - timedelta(minutes=20),
    )


# ---------------------------------------------------------------- normal and low


def test_open_chat_with_nothing_urgent_is_normal():
    p = chat_priority(chat(pending=draft()), k=K, now=NOW)
    assert p.level == "normal"
    assert p.reasons == []


def test_unanswered_chat_without_a_draft_is_normal():
    assert chat_priority(chat(unanswered=True), k=K, now=NOW).level == "normal"


def test_answered_chat_is_low():
    p = chat_priority(chat(), k=K, now=NOW)
    assert (p.level, p.reasons) == ("low", ["Answered"])


def test_handled_outside_is_low():
    p = chat_priority(chat(handled_at=NOW - timedelta(minutes=1)), k=K, now=NOW)
    assert (p.level, p.reasons) == ("low", ["Handled outside the chat"])


def test_open_chat_whose_window_closed_is_low():
    p = chat_priority(chat(unanswered=True, last_inbound_ago=timedelta(hours=25)), k=K, now=NOW)
    assert (p.level, p.reasons) == ("low", ["The 24-hour reply window has closed"])


def test_a_lead_that_never_wrote_is_low():
    p = chat_priority(chat(last_inbound_ago=None), k=K, now=NOW)
    assert p.level == "low"


# ---------------------------------------------------------------- each high rule


def test_window_closing_soon_is_high():
    p = chat_priority(
        chat(unanswered=True, last_inbound_ago=timedelta(hours=22), waiting_for=None),
        k=K,
        now=NOW,
    )
    assert (p.level, p.reasons) == ("high", ["The reply window closes in 2 h"])


def test_window_warning_follows_the_setting():
    k = knowledge(window_warning_hours=1)
    p = chat_priority(
        chat(unanswered=True, last_inbound_ago=timedelta(hours=22), waiting_for=None),
        k=k,
        now=NOW,
    )
    assert p.level == "normal"


def test_window_closing_in_minutes_says_minutes():
    p = chat_priority(
        chat(
            unanswered=True,
            last_inbound_ago=timedelta(hours=23, minutes=35),
            waiting_for=None,
        ),
        k=K,
        now=NOW,
    )
    assert p.reasons == ["The reply window closes in 25 min"]


def test_failed_fact_check_is_high():
    failed = draft(check_failures=[{"code": "price_mismatch", "detail": "₹900 isn't a price"}])
    p = chat_priority(chat(pending=failed), k=K, now=NOW)
    assert (p.level, p.reasons) == ("high", ["The draft failed a fact check"])


def test_routing_only_check_failures_are_not_an_alert():
    routed = draft(check_failures=[{"code": "unknown_category", "detail": "x"}])
    assert chat_priority(chat(pending=routed), k=K, now=NOW).level == "normal"


def test_sensitive_category_is_high():
    p = chat_priority(chat(pending=draft(categories=["refunds"])), k=K, now=NOW)
    assert (p.level, p.reasons) == ("high", ["It's about a sensitive topic"])


def test_assistant_asking_for_a_person_is_high():
    asked = draft(needs_human=True, needs_human_reason="Wants a group discount")
    p = chat_priority(chat(pending=asked), k=K, now=NOW)
    assert (p.level, p.reasons) == ("high", ["The assistant asked for a person"])


def test_undelivered_last_reply_is_high():
    p = chat_priority(chat(unanswered=True, last_reply=reply("failed")), k=K, now=NOW)
    assert (p.level, p.reasons) == ("high", ["Our last reply wasn't delivered"])


def test_delivered_last_reply_is_not_an_alarm():
    p = chat_priority(chat(unanswered=True, last_reply=reply("read")), k=K, now=NOW)
    assert p.level == "normal"


def test_failed_automatic_send_is_high():
    p = chat_priority(chat(pending=draft(send_error="WhatsApp refused it")), k=K, now=NOW)
    assert (p.level, p.reasons) == ("high", ["An automatic send failed"])


def test_waiting_too_long_is_high():
    p = chat_priority(chat(unanswered=True, waiting_for=timedelta(minutes=80)), k=K, now=NOW)
    assert (p.level, p.reasons) == ("high", ["Waiting 1 h 20 min"])


def test_slow_threshold_follows_the_setting():
    k = knowledge(slow_minutes=120)
    p = chat_priority(chat(unanswered=True, waiting_for=timedelta(minutes=80)), k=k, now=NOW)
    assert p.level == "normal"


def test_every_reason_that_applies_is_listed():
    worst = draft(
        categories=["refunds"],
        needs_human=True,
        check_failures=[{"code": "unknown_url", "detail": "x"}],
        send_error="refused",
    )
    p = chat_priority(
        chat(
            pending=worst,
            last_inbound_ago=timedelta(hours=21),
            waiting_for=timedelta(hours=2),
            last_reply=reply("failed"),
        ),
        k=K,
        now=NOW,
    )
    assert p.level == "high"
    assert p.reasons == [
        "The reply window closes in 3 h",
        "The draft failed a fact check",
        "It's about a sensitive topic",
        "The assistant asked for a person",
        "Our last reply wasn't delivered",
        "An automatic send failed",
        "Waiting 2 h",
    ]


def test_rank_orders_high_before_normal_before_low():
    high = chat_priority(chat(pending=draft(send_error="x")), k=K, now=NOW)
    normal = chat_priority(chat(pending=draft()), k=K, now=NOW)
    low = chat_priority(chat(), k=K, now=NOW)
    assert high.rank < normal.rank < low.rank
