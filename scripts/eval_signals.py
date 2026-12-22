"""Run the signal cases in evals/signals.yaml against the real Claude API.

    uv run python scripts/eval_signals.py [knowledge folder]

Uses the default model and effort (Settings), the example knowledge (eventco unless another
folder is given) and made-up conversations. Needs Claude credentials (ANTHROPIC_API_KEY, from
the environment or .env) and costs a few cents. Prints one line per case and exits non-zero if
any case fails. Quotes are checked exactly as the worker checks them (core/signals.py), so an
invented quote counts as no signal.
"""

import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anthropic
import yaml

from wingman_leads.assistant.drafter import ClaudeDrafter
from wingman_leads.assistant.schema import HistoryItem, Signal
from wingman_leads.core.drafting import starting_choice
from wingman_leads.core.signals import checked
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import BUILTIN_SIGNALS, SignalDef
from wingman_leads.settings import Settings

CASES = Path(__file__).resolve().parent.parent / "evals" / "signals.yaml"


def history(conversation: list[dict], now: datetime) -> list[HistoryItem]:
    items = []
    for i, turn in enumerate(conversation):
        at = now - timedelta(minutes=len(conversation) - i)
        direction, text = ("in", turn["lead"]) if "lead" in turn else ("out", turn["business"])
        items.append(HistoryItem(direction=direction, text=text, kind="text", at=at))
    return items


def judge(
    case: dict,
    items: list[HistoryItem],
    reported: list[Signal],
    listed: Sequence[SignalDef] = BUILTIN_SIGNALS,
) -> list[str]:
    """What is wrong with the reported signals for this case (empty: it passes)."""
    lead_texts = [(i, item.text or "") for i, item in enumerate(items) if item.direction == "in"]
    kept = [signal for signal, _ in checked(reported, list(reversed(lead_texts)), listed)]
    by_type = {s.type: s for s in kept}
    invented = {s.type for s in reported} - set(by_type)
    problems = []
    for want in case.get("expect", []):
        got = by_type.get(want["type"])
        if got is None:
            why = " (its quote isn't in the lead's messages)" if want["type"] in invented else ""
            problems.append(f"missing {want['type']}{why}")
            continue
        for field in ("strength", "kind"):
            if field in want and getattr(got, field) != want[field]:
                problems.append(f"{want['type']} {field} {getattr(got, field)}, not {want[field]}")
    problems += [f"reported {t}" for t in case.get("forbid", []) if t in by_type]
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
        outcome = drafter.draft(k, items, now)
        if outcome.result is None:
            problems = [f"no draft: {outcome.error}"]
        else:
            problems = judge(case, items, outcome.result.signals, k.signals)
        failed += bool(problems)
        status = "FAIL" if problems else "ok"
        print(f"{status:4} {case['id']}: {'; '.join(problems) or 'as expected'}")
    print(f"{failed} of the cases failed with {choice.model} at {choice.effort} effort")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
