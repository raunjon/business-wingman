"""Run the setup agent on the fixture sets in evals/setup/ against the real Claude API.

    uv run python scripts/eval_setup.py [--model MODEL] [--effort EFFORT] [set ...]

Each set is a copy of an example business with its templates replaced by the set's
templates.yaml (no purposes or sources filled in) and no path.yaml. The agent's proposal is
scored against the set's case.yaml: how many template purposes it got right, and whether the
path's ending, confirmation template, templates in order and human stage match. Uses the
Settings model and effort unless given. Needs Claude credentials (ANTHROPIC_API_KEY, from the
environment or .env) and costs a few cents a set. Nothing is saved to a database.
"""

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

import anthropic
import yaml

from wingman_leads.assistant.models import DraftingChoice
from wingman_leads.core.drafting import starting_choice
from wingman_leads.knowledge.loader import read_folder
from wingman_leads.settings import Settings
from wingman_leads.setup_agent.agent import SetupRun, run_setup

ROOT = Path(__file__).resolve().parent.parent
SETS = ROOT / "evals" / "setup"
PATH_CHECKS = ("ending", "confirmation_template", "templates", "human_stage")


def load_case(name: str) -> dict:
    return yaml.safe_load((SETS / name / "case.yaml").read_text(encoding="utf-8"))


def prepare(name: str, into: Path) -> Path:
    """The set's knowledge folder: the example business with the set's templates, no path."""
    case = load_case(name)
    folder = into / name
    shutil.copytree(ROOT / case["knowledge"], folder)
    shutil.copy(SETS / name / "templates.yaml", folder / "templates.yaml")
    (folder / "path.yaml").unlink(missing_ok=True)
    return folder


def score(case: dict, run: SetupRun) -> dict:
    """What the run got right: purposes (right, out of), each path check, and misses in words."""
    misses: list[str] = []
    after = run.files.get("templates.yaml", {}).get("after")
    labelled = {
        f"{t['name']}/{t['language']}": t.get("purpose") for t in yaml.safe_load(after or "[]")
    }
    right = 0
    for key, want in case["purposes"].items():
        if labelled.get(key) == want:
            right += 1
        else:
            misses.append(f"{key}: {labelled.get(key)}, not {want}")

    path = yaml.safe_load(run.files.get("path.yaml", {}).get("after") or "{}") or {}
    stages = path.get("stages", [])
    got = {
        "ending": path.get("ending"),
        "confirmation_template": path.get("confirmation_template"),
        "templates": [s["template"] for s in stages if s.get("template")],
        "human_stage": any(s.get("kind") == "human" for s in stages),
    }
    checks = {}
    for check in PATH_CHECKS:
        checks[check] = got[check] == case["path"][check]
        if not checks[check]:
            misses.append(f"path {check}: {got[check]}, not {case['path'][check]}")
    return {
        "purposes": (right, len(case["purposes"])),
        "path": checks,
        "passes_check": not run.problems,
        "misses": misses,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("sets", nargs="*", default=sorted(p.name for p in SETS.iterdir()))
    parser.add_argument("--model")
    parser.add_argument("--effort")
    args = parser.parse_args()

    settings = Settings()
    start = starting_choice(settings)
    choice = DraftingChoice(args.model or start.model, args.effort or start.effort)
    key = settings.anthropic_api_key
    client = anthropic.Anthropic(api_key=key.get_secret_value()) if key else anthropic.Anthropic()

    totals = {"purposes": [0, 0], "path": [0, 0], "cost": 0.0}
    failed = False
    print(f"Setup eval: {choice.model}, {choice.effort} effort")
    with tempfile.TemporaryDirectory() as tmp:
        for name in args.sets:
            run = run_setup(client, choice, read_folder(prepare(name, Path(tmp))))
            totals["cost"] += run.cost_usd or 0
            if run.error:
                failed = True
                print(f"{name}: no proposal ({run.error})")
                continue
            result = score(load_case(name), run)
            right, of = result["purposes"]
            path_right = sum(result["path"].values())
            totals["purposes"][0] += right
            totals["purposes"][1] += of
            totals["path"][0] += path_right
            totals["path"][1] += len(PATH_CHECKS)
            check = "passes check" if result["passes_check"] else f"{len(run.problems)} problems"
            print(
                f"{name}: purposes {right}/{of}, path {path_right}/{len(PATH_CHECKS)}, {check}, "
                f"{run.attempts} attempt(s), ${run.cost_usd or 0:.4f}"
            )
            for miss in result["misses"]:
                print(f"  - {miss}")
            for problem in run.problems:
                print(f"  ! {problem}")
    p, pt = totals["purposes"]
    s, st = totals["path"]
    print(f"Total: purposes {p}/{pt}, path {s}/{st}, ${totals['cost']:.4f}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
