"""Draft every missing template for the example businesses against the real Claude API, for
review by hand (BW-69).

    uv run python scripts/eval_drafts.py [--model M] [--effort E] [--out FILE] [business ...]

For each business in examples/ (eventco and shopco by default), the gaps are the standard
purposes with no approved template, as the Setup page lists them. Each gap is drafted once; the
drafts, their category notes and any rule problems are written as Markdown (to --out, or
printed) to read and judge: does it sound like business.md, use only facts from the files, pick
the right category and variables? Needs Claude credentials (ANTHROPIC_API_KEY, from the
environment or .env) and costs a few cents. Nothing is saved to a database.
"""

import argparse
import sys
from pathlib import Path

import anthropic

from wingman_leads.assistant.models import DraftingChoice
from wingman_leads.core.drafting import starting_choice
from wingman_leads.knowledge.loader import read_folder
from wingman_leads.settings import Settings
from wingman_leads.setup_agent.drafter import draft_template
from wingman_leads.setup_agent.proposal import current_templates, gaps

ROOT = Path(__file__).resolve().parent.parent
BUSINESSES = ("eventco", "shopco")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("businesses", nargs="*", default=list(BUSINESSES))
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    settings = Settings()
    start = starting_choice(settings)
    choice = DraftingChoice(args.model or start.model, args.effort or start.effort)
    key = settings.anthropic_api_key
    client = anthropic.Anthropic(api_key=key.get_secret_value()) if key else anthropic.Anthropic()

    lines = [f"# Template drafts: {choice.model}, {choice.effort} effort", ""]
    cost, failed = 0.0, False
    for business in args.businesses:
        files = read_folder(ROOT / "examples" / business)
        missing = gaps(current_templates(files))
        lines += [f"## {business}", "", f"Gaps: {', '.join(g['purpose'] for g in missing)}", ""]
        for gap in missing:
            run = draft_template(client, choice, files, gap["purpose"])
            cost += run.cost_usd or 0
            lines.append(
                f"### {gap['purpose']} ({run.attempts} attempt(s), ${run.cost_usd or 0:.4f})"
            )
            if run.draft is None:
                failed = True
                lines += [f"No draft: {run.error}", ""]
                continue
            d = run.draft
            lines += [
                f"`{d['name']}` ({d['language']}), {d['category']}: {d['category_reason']}",
                "",
                *(f"> **{d['header']}**" for _ in [0] if d["header"]),
                *(f"> {line}" for line in d["body"].splitlines()),
                *(f"> _{d['footer']}_" for _ in [0] if d["footer"]),
                *(f"> [{b['text']}]" for b in d["buttons"]),
                "",
                *(
                    f"- `{{{{{v['key']}}}}}` {v['part']}: {v['source']}, e.g. {v['example']}"
                    for v in d["variables"]
                ),
                *(f"- **problem:** {p}" for p in run.problems),
                "",
            ]
    lines.append(f"Total: ${cost:.4f}")
    text = "\n".join(lines) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        print(f"Wrote {args.out} (${cost:.4f})")
    else:
        print(text)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
