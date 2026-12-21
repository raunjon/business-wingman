"""The signal eval set and its judge, without the API: the cases load, and the judge counts an
invented quote as no signal."""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import yaml

from wingman_leads.assistant.schema import Signal

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("eval_signals", ROOT / "scripts/eval_signals.py")
eval_signals = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eval_signals)

TYPES = {
    "interested",
    "ready_to_book",
    "objection",
    "not_interested",
    "asked_for_a_person",
    "wants_a_call",
}
NOW = datetime(2026, 12, 21, 10, tzinfo=UTC)


def cases() -> dict[str, dict]:
    data = yaml.safe_load((ROOT / "evals/signals.yaml").read_text())
    return {case["id"]: case for case in data["cases"]}


def test_the_cases_cover_the_ticket_and_name_real_types():
    all_cases = cases()
    assert {"clear_how_do_i_pay", "soft_maybe_next_time", "price_objection"} <= set(all_cases)
    for case in all_cases.values():
        named = {w["type"] for w in case.get("expect", [])} | set(case.get("forbid", []))
        assert named <= TYPES
        assert any("lead" in turn for turn in case["conversation"])


def test_the_judge_passes_a_quoted_signal():
    case = cases()["clear_how_do_i_pay"]
    items = eval_signals.history(case["conversation"], NOW)
    signal = Signal(type="ready_to_book", strength="clear", objection=None, quote="how do I pay")

    assert eval_signals.judge(case, items, [signal]) == []


def test_the_judge_drops_an_invented_quote():
    case = cases()["clear_how_do_i_pay"]
    items = eval_signals.history(case["conversation"], NOW)
    invented = Signal(
        type="ready_to_book", strength="clear", objection=None, quote="I'll take two tickets"
    )

    assert eval_signals.judge(case, items, [invented]) == [
        "missing ready_to_book (its quote isn't in the lead's messages)"
    ]


def test_the_business_words_are_not_evidence():
    case = cases()["price_objection"]
    items = eval_signals.history(case["conversation"], NOW)
    quoting_business = Signal(
        type="objection", strength="clear", objection="price", quote="including one drink"
    )

    assert eval_signals.judge(case, items, [quoting_business])[0].startswith("missing objection")
