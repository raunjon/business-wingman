"""Draft two replies with the real Claude API, to check the drafter end to end by hand.

    uv run python scripts/try_drafter.py [knowledge folder]

Needs Claude credentials (``ant auth login``, or ``ANTHROPIC_API_KEY``) and costs a few
cents. Uses the example knowledge (eventco unless another folder is given) and a made-up
lead, never real customer data. The second call should show cache reads: the system prompt
is the same, so it comes from the cache. Exits non-zero if it doesn't, or if either call fails.
"""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anthropic

from wingman_leads.assistant.drafter import ClaudeDrafter
from wingman_leads.assistant.schema import HistoryItem
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.settings import Settings


def main() -> int:
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("examples/eventco")
    k = load_knowledge(folder)
    model = Settings.model_fields["wingman_model"].default
    effort = Settings.model_fields["wingman_effort"].default
    drafter = ClaudeDrafter(anthropic.Anthropic(), model, effort)

    now = datetime.now(UTC)
    leads = [
        [HistoryItem(direction="in", text="Hi! When is your next event?", kind="text", at=now)],
        [
            HistoryItem(
                direction="in", text="How much is it?", kind="text", at=now - timedelta(minutes=1)
            ),
            HistoryItem(direction="in", text="And can I come alone?", kind="text", at=now),
        ],
    ]
    ok = True
    for i, history in enumerate(leads, 1):
        outcome = drafter.draft(k, history, now)
        print(f"--- call {i}: {outcome.model}, prompt {outcome.prompt_version}")
        print(
            f"tokens: {outcome.input_tokens} in, {outcome.output_tokens} out, "
            f"{outcome.cache_read_tokens} cache read, {outcome.cache_write_tokens} cache write"
        )
        if outcome.result is None:
            print(f"error: {outcome.error}")
            ok = False
            continue
        r = outcome.result
        print(f"categories: {r.categories}  citations: {r.citations}")
        print(f"confidence: {r.confidence}  language: {r.language}")
        print(f"needs_human: {r.needs_human} {r.needs_human_reason!r}")
        print(f"reply:\n{r.reply}\n")
        if i == 2 and outcome.cache_read_tokens == 0:
            print("no cache reads on the second call")
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
