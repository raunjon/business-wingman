from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from wingman_leads.assistant.prompt import PROMPT_VERSION, build_system_prompt, build_user_turn
from wingman_leads.assistant.schema import HistoryItem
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
    assert PROMPT_VERSION == "draft-v5"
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
