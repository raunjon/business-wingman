"""The lead-status eval set and its judge (BW-93), without the API: the cases load, cover the
ticket's three, turn into statuses the prompt shows, and the judge reads needs_human and the
reply."""

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from wingman_leads.assistant.prompt import build_user_turn
from wingman_leads.assistant.schema import DraftResult

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("eval_status", ROOT / "scripts/eval_status.py")
eval_status = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eval_status)

NOW = datetime(2026, 12, 21, 10, tzinfo=UTC)


def cases() -> dict[str, dict]:
    data = yaml.safe_load((ROOT / "evals/status.yaml").read_text())
    return {case["id"]: case for case in data["cases"]}


def draft(reply: str, needs_human: bool) -> DraftResult:
    return DraftResult(
        categories=["other"],
        reply=reply,
        citations=[],
        confidence="high",
        needs_human=needs_human,
        needs_human_reason="check" if needs_human else "",
        language="en",
    )


def test_the_cases_cover_the_ticket():
    assert {
        "paid_two_minutes_ago_asks_for_ticket",
        "says_paid_but_no_payment_after_an_hour",
        "no_answer_asks_why_nobody_called",
    } <= set(cases())
    for case in cases().values():
        assert any("lead" in turn for turn in case["conversation"])
        assert case["expect"]


def test_a_case_becomes_a_status_the_prompt_shows():
    case = cases()["paid_two_minutes_ago_asks_for_ticket"]

    status = eval_status.status(case, NOW)

    assert status.stage == "Ticket"
    assert status.events[0].at == NOW - timedelta(minutes=2)
    turn = build_user_turn(
        eval_status.history(case["conversation"], NOW), NOW, "UTC", status=status
    )
    assert "- Payment received: Mon 21 Dec 2026, 9:58 AM (2 minutes ago)" in turn


def test_the_judge_checks_needs_human_and_the_reply():
    paid = cases()["paid_two_minutes_ago_asks_for_ticket"]
    missing = cases()["says_paid_but_no_payment_after_an_hour"]
    no_answer = cases()["no_answer_asks_why_nobody_called"]

    assert eval_status.judge(paid, draft("It comes automatically in a few minutes.", False)) == []
    assert eval_status.judge(paid, draft("Let me check.", True)) == [
        "needs_human True, not False",
        "reply doesn't match /automatic|few minutes|on its way|shortly|soon/",
    ]
    assert eval_status.judge(missing, draft("A team member will check.", True)) == []
    assert eval_status.judge(missing, draft("Your ticket is on its way!", False))
    assert eval_status.judge(no_answer, draft("Sorry! When suits you for a call?", False)) == []
    assert eval_status.judge(no_answer, draft("Sorry about that.", False))
