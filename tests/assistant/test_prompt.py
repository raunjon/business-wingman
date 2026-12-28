from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from wingman_leads.assistant.prompt import PROMPT_VERSION, build_system_prompt, build_user_turn
from wingman_leads.assistant.schema import HistoryItem, LeadStatus, StatusEvent, StatusOutcome
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import Knowledge

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
TZ = "Asia/Kolkata"
NOW = datetime(2026, 12, 16, 10, 0, tzinfo=ZoneInfo(TZ))


@pytest.fixture(scope="module", params=["eventco", "shopco"])
def k(request) -> Knowledge:
    return load_knowledge(EXAMPLES / request.param)


@pytest.fixture(scope="module")
def eventco() -> Knowledge:
    return load_knowledge(EXAMPLES / "eventco")


def msg(direction: str, text: str | None, minute: int = 0) -> HistoryItem:
    return HistoryItem(
        direction=direction,
        text=text,
        kind="text" if text is not None else "other",
        at=datetime(2026, 12, 16, 9, minute, tzinfo=ZoneInfo(TZ)),
    )


# ---------------------------------------------------------------- system prompt


def test_system_prompt_labels_every_entry_and_category(k):
    prompt = build_system_prompt(k)

    for entry_id in k.entry_ids():
        assert f"[{entry_id}]" in prompt
    for category in k.categories:
        assert f"- {category.id}: {category.description}" in prompt
    assert k.settings.name in prompt


def test_system_prompt_is_identical_between_calls_and_leads(k):
    # Two leads, two conversations: the cached part must not change.
    first = build_system_prompt(k)
    build_user_turn([msg("in", "hi")], NOW, TZ)
    build_user_turn([msg("in", "price?"), msg("out", "₹1500")], NOW, TZ, offering_id="offering:x")

    assert build_system_prompt(k) == first


def test_system_prompt_has_no_conversation_text_or_current_time(eventco):
    prompt = build_system_prompt(eventco)
    turn = build_user_turn([msg("in", "zebra-marker question")], NOW, TZ)

    assert "zebra-marker" in turn
    assert "zebra-marker" not in prompt
    assert "16 Dec" not in prompt
    assert "Current local time" not in prompt


def test_system_prompt_renders_offerings_in_business_time(eventco):
    prompt = build_system_prompt(eventco)

    assert "Starts: Sat 19 Dec 2026, 7:00 PM" in prompt
    assert "Starts: Fri 20 Nov 2026, 7:30 PM" in prompt
    assert "Price: ₹1500" in prompt
    assert "Payment link: https://pay.example.com/ev1" in prompt
    assert "Status: current" in prompt
    assert "Status: past" in prompt


def test_system_prompt_states_the_rules(eventco):
    prompt = build_system_prompt(eventco)

    assert eventco.settings.bot_disclosure in prompt
    assert "never claim to be a person" in prompt
    assert "Use only facts from the knowledge below" in prompt
    assert 'not writing in English, set language to "other" and needs_human to true' in prompt
    assert 'If no category fits, use "other"' in prompt


def test_system_prompt_marks_sensitive_categories(eventco):
    prompt = build_system_prompt(eventco)

    assert "- safety: Feeling safe, who else attends, privacy, conduct. (sensitive)" in prompt
    assert "- price: What it costs and what the ticket includes.\n" in prompt
    assert "marked (sensitive), always set needs_human to true" in prompt


def test_system_prompt_lists_knowledge_after_rules_and_categories(eventco):
    prompt = build_system_prompt(eventco)

    assert prompt.index("# Rules") < prompt.index("# Categories") < prompt.index("# Knowledge")


# ---------------------------------------------------------------- request part


def test_user_turn_starts_with_local_time():
    turn = build_user_turn([msg("in", "hi")], NOW, TZ)

    assert turn.startswith("Current local time: Wed 16 Dec 2026, 10:00 AM\n")


def test_user_turn_converts_now_to_business_time():
    utc_now = datetime(2026, 12, 16, 4, 30, tzinfo=ZoneInfo("UTC"))

    assert build_user_turn([], utc_now, TZ).startswith(
        "Current local time: Wed 16 Dec 2026, 10:00 AM"
    )


def test_user_turn_renders_history():
    history = [
        msg("in", "hi", 1),
        msg("out", "hello", 2),
        msg("in", None, 3),
        msg("in", "price?", 4),
    ]

    turn = build_user_turn(history, NOW, TZ)

    assert "[lead] hi\n[business] hello\n[lead sent a non-text message]\n[lead] price?\n" in turn
    assert turn.endswith("Draft the next reply.")


def test_user_turn_says_this_is_the_first_reply_when_the_business_has_not_written():
    assert "first reply to this lead" in build_user_turn([msg("in", "hi")], NOW, TZ)
    assert "first reply" not in build_user_turn([msg("in", "hi"), msg("out", "hello")], NOW, TZ)


def test_user_turn_names_the_offering_when_known():
    with_offering = build_user_turn([msg("in", "hi")], NOW, TZ, offering_id="offering:ev1")
    without = build_user_turn([msg("in", "hi")], NOW, TZ)

    assert "This lead is asking about offering:ev1." in with_offering
    assert "asking about" not in without


def test_prompt_version_fits_the_draft_column():
    assert PROMPT_VERSION == "draft-v7"
    assert len(PROMPT_VERSION) <= 64


def test_a_bare_offering_id_is_named_as_cited():
    turn = build_user_turn([msg("in", "hi")], NOW, TZ, offering_id="ev1")

    assert "This lead is asking about offering:ev1." in turn


def test_the_prompt_asks_for_the_offering(eventco):
    assert "Set offering to the id of the offering" in build_system_prompt(eventco)


def test_the_user_turn_names_the_facts_the_lead_still_needs():
    turn = build_user_turn([msg("in", "hi")], NOW, TZ, offering_id="ev1", missing=["date", "price"])
    assert "hasn't been told its date and price yet" in turn
    assert turn.index("asking about offering:ev1") < turn.index("date and price")
    # Nothing missing, nothing said.
    assert "hasn't been told" not in build_user_turn([msg("in", "hi")], NOW, TZ, "ev1", [])


# ---------------------------------------------------------------- the lead's status (BW-93)


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 12, 16, hour, minute, tzinfo=ZoneInfo(TZ))


def full_status() -> LeadStatus:
    return LeadStatus(
        stage="Ticket",
        stage_since=at(9, 58),
        events=[
            StatusEvent(name="payment_received", at=at(9, 58)),
            StatusEvent(name="ticket_issued", at=datetime(2026, 12, 15, 4, 30, tzinfo=UTC)),
        ],
        outcome=StatusOutcome(outcome="No answer", reason="rang twice", at=at(7, 0)),
        converted_at=at(9, 48),
    )


def test_the_user_turn_carries_each_part_of_the_lead_status():
    turn = build_user_turn([msg("in", "where is my ticket?")], NOW, TZ, status=full_status())

    assert "What has happened to this lead" in turn
    assert "- Stage: Ticket, since Wed 16 Dec 2026, 9:58 AM (2 minutes ago)" in turn
    assert "- Payment received: Wed 16 Dec 2026, 9:58 AM (2 minutes ago)" in turn
    # A time in UTC is shown in the business's zone; older ones in hours or days.
    assert "- Ticket issued: Tue 15 Dec 2026, 10:00 AM (1 day ago)" in turn
    assert '- Last call: No answer ("rang twice"), Wed 16 Dec 2026, 7:00 AM (3 hours ago)' in turn
    assert "- Converted: Wed 16 Dec 2026, 9:48 AM (12 minutes ago)" in turn
    # Before the conversation, after the time.
    assert turn.index("Current local time") < turn.index("What has happened")
    assert turn.index("What has happened") < turn.index("Conversation so far")


def test_the_status_block_is_left_out_for_a_lead_with_none():
    plain = build_user_turn([msg("in", "hi")], NOW, TZ)

    assert "What has happened" not in plain
    assert build_user_turn([msg("in", "hi")], NOW, TZ, status=None) == plain
    assert build_user_turn([msg("in", "hi")], NOW, TZ, status=LeadStatus()) == plain


def test_only_the_parts_the_lead_has_are_shown():
    status = LeadStatus(outcome=StatusOutcome(outcome="Maybe", reason="", at=at(9, 0)))

    turn = build_user_turn([msg("in", "hi")], NOW, TZ, status=status)

    assert "- Last call: Maybe, Wed 16 Dec 2026, 9:00 AM (1 hour ago)" in turn
    assert "Stage:" not in turn and "Converted:" not in turn


def test_relative_times_read_naturally():
    def line(moment: datetime) -> str:
        turn = build_user_turn([], NOW, TZ, status=LeadStatus(converted_at=moment))
        return next(x for x in turn.splitlines() if x.startswith("- Converted"))

    assert line(at(9, 59)).endswith("(1 minute ago)")
    assert line(at(10, 0)).endswith("(just now)")
    assert line(at(7, 59)).endswith("(2 hours ago)")
    assert line(datetime(2026, 12, 10, 10, 0, tzinfo=ZoneInfo(TZ))).endswith("(6 days ago)")
    # An event your system dated a little ahead of the clock.
    assert line(at(10, 5)).endswith("(in 5 minutes)")


def test_the_rules_say_how_to_use_the_status(eventco):
    prompt = build_system_prompt(eventco)

    assert "only to answer the lead" in prompt
    assert "never quote" in prompt
    assert "says they paid" in prompt


def test_an_faq_with_buttons_says_so(eventco):
    prompt = build_system_prompt(eventco)

    assert (
        "[faq:call-time]\nQ: When will you call me?\nA: Our team calls between 11 AM and 9 PM"
        in prompt
    )
    assert "Buttons sent with the reply: 11 AM – 3 PM | 3 – 6 PM | 6 – 9 PM" in prompt
    assert "[faq:parking]\nQ: Is there parking at the venue?\nA: " in prompt
    assert prompt.count("Buttons sent with the reply") == 1
    assert "13. An FAQ with buttons" in prompt
