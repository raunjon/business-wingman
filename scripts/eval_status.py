"""Run the lead-status cases in evals/status.yaml against the real Claude API (BW-93).

    uv run python scripts/eval_status.py [knowledge folder]

Uses the default model and effort (Settings), the example knowledge (eventco unless another
folder is given), made-up conversations and a made-up status for each lead. Needs Claude
credentials (ANTHROPIC_API_KEY, from the environment or .env) and costs a few cents. Prints one
line per case and exits non-zero if any case fails.
"""

import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anthropic
import yaml

from wingman_leads.assistant.drafter import ClaudeDrafter
from wingman_leads.assistant.schema import (
    DraftResult,
    HistoryItem,
    LeadStatus,
    StatusEvent,
    StatusOutcome,
)
from wingman_leads.core.drafting import starting_choice
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.settings import Settings

CASES = Path(__file__).resolve().parent.parent / "evals" / "status.yaml"


def history(conversation: list[dict], now: datetime) -> list[HistoryItem]:
    items = []
    for i, turn in enumerate(conversation):
        at = now - timedelta(minutes=len(conversation) - i)
        direction, text = ("in", turn["lead"]) if "lead" in turn else ("out", turn["business"])
        items.append(HistoryItem(direction=direction, text=text, kind="text", at=at))
    return items


def status(case: dict, now: datetime) -> LeadStatus:
    """The case's status, its minutes turned into times before `now`."""
    given = case.get("status", {})

    def ago(part: dict) -> datetime:
        return now - timedelta(minutes=part["minutes_ago"])

    stage = given.get("stage")
    outcome = given.get("outcome")
    return LeadStatus(
        stage=stage["name"] if stage else None,
        stage_since=ago(stage) if stage else None,
        events=[StatusEvent(name=e["name"], at=ago(e)) for e in given.get("events", [])],
        outcome=StatusOutcome(outcome=outcome["outcome"], reason=outcome["reason"], at=ago(outcome))
        if outcome
        else None,
        converted_at=ago(given["converted"]) if "converted" in given else None,
    )


def judge(case: dict, result: DraftResult) -> list[str]:
    """What is wrong with the draft for this case (empty: it passes)."""
    expect = case.get("expect", {})
    problems = []
    if "needs_human" in expect and result.needs_human != expect["needs_human"]:
        problems.append(f"needs_human {result.needs_human}, not {expect['needs_human']}")
    pattern = expect.get("reply_matches")
    if pattern and not re.search(pattern, result.reply, re.IGNORECASE):
        problems.append(f"reply doesn't match /{pattern}/")
    return problems


def main() -> int:
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("examples/eventco")
    k = load_knowledge(folder)
    settings = Settings(dashboard_password="eval", session_secret="eval")
    choice = starting_choice(settings)
    key = settings.anthropic_api_key
    client = anthropic.Anthropic(api_key=key.get_secret_value() if key else None)
    drafter = ClaudeDrafter(client, lambda: choice)

    now = datetime.now(UTC)
    failed = 0
    for case in yaml.safe_load(CASES.read_text())["cases"]:
        items = history(case["conversation"], now)
        outcome = drafter.draft(k, items, now, status=status(case, now))
        if outcome.result is None:
            problems = [f"no draft: {outcome.error}"]
        else:
            problems = judge(case, outcome.result)
        failed += bool(problems)
        label = "FAIL" if problems else "ok"
        print(f"{label:4} {case['id']}: {'; '.join(problems) or 'as expected'}")
    print(f"{failed} of the cases failed with {choice.model} at {choice.effort} effort")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
