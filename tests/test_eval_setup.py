"""The setup eval sets and their scoring, without the API: every set loads and names templates
it has, a set's own answer scores full marks, and a wrong one is counted."""

import importlib.util
from pathlib import Path

import pytest
import yaml

from wingman_leads.knowledge.check import check_templates
from wingman_leads.knowledge.loader import load_templates
from wingman_leads.setup_agent.agent import SetupRun

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("eval_setup", ROOT / "scripts/eval_setup.py")
eval_setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eval_setup)

SETS = ("eventco", "shopco", "messy")


def _answer(case: dict, folder: Path) -> SetupRun:
    """A run that proposes exactly what the case expects."""
    templates = yaml.safe_load((folder / "templates.yaml").read_text())
    for t in templates:
        t["purpose"] = case["purposes"][f"{t['name']}/{t['language']}"]
    stages = [{"id": "call", "name": "Call", "kind": "human", "when": {"signals": ["x"]}}]
    stages += [
        {"id": f"s{i}", "name": n, "kind": "assistant", "when": {"event": "x"}, "template": n}
        for i, n in enumerate(case["path"]["templates"])
    ]
    path = {
        "ending": case["path"]["ending"],
        "confirmation_template": case["path"]["confirmation_template"],
        "stages": stages,
    }
    return SetupRun(
        model="claude-opus-5-5",
        effort="high",
        files={
            "templates.yaml": {"before": "", "after": yaml.safe_dump(templates)},
            "path.yaml": {"before": None, "after": yaml.safe_dump(path)},
        },
    )


@pytest.mark.parametrize("name", SETS)
def test_each_set_loads_and_names_its_own_templates(name, tmp_path):
    case = eval_setup.load_case(name)
    folder = eval_setup.prepare(name, tmp_path)

    templates = load_templates((folder / "templates.yaml").read_bytes())
    assert check_templates(templates) == []
    assert not (folder / "path.yaml").exists()
    assert all(t.purpose is None for t in templates)
    keys = {f"{t.name}/{t.language}" for t in templates}
    assert set(case["purposes"]) == keys
    names = {t.name for t in templates}
    assert set(case["path"]["templates"]) <= names
    assert case["path"]["confirmation_template"] in names


def test_the_messy_set_has_what_the_ticket_asks_for():
    templates = load_templates((ROOT / "evals/setup/messy/templates.yaml").read_bytes())
    assert any(t.status == "rejected" for t in templates)
    languages = {}
    for t in templates:
        languages.setdefault(t.name, set()).add(t.language)
    assert any(len(langs) == 2 for langs in languages.values())


@pytest.mark.parametrize("name", SETS)
def test_the_expected_answer_scores_full_marks(name, tmp_path):
    case = eval_setup.load_case(name)
    run = _answer(case, eval_setup.prepare(name, tmp_path))

    result = eval_setup.score(case, run)

    assert result["purposes"] == (len(case["purposes"]), len(case["purposes"]))
    assert all(result["path"].values())
    assert result["misses"] == []


def test_wrong_answers_are_counted(tmp_path):
    case = eval_setup.load_case("messy")
    run = _answer(case, eval_setup.prepare("messy", tmp_path))
    templates = yaml.safe_load(run.files["templates.yaml"]["after"])
    templates[0]["purpose"] = "other"
    run.files["templates.yaml"]["after"] = yaml.safe_dump(templates)
    path = yaml.safe_load(run.files["path.yaml"]["after"])
    path["ending"] = "handoff"
    run.files["path.yaml"]["after"] = yaml.safe_dump(path)

    result = eval_setup.score(case, run)

    assert result["purposes"] == (5, 6)
    assert result["path"]["ending"] is False
    assert "msg_1/en: other, not welcome" in result["misses"]
