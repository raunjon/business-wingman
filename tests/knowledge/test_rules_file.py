"""rules.yaml (BW-76): the interest rules, optional, checked against signals.yaml."""

import shutil
from pathlib import Path

import pytest
import yaml

from wingman_leads.knowledge.check import check_knowledge
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import BUILTIN_RULES, KnowledgeError

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", copy)
    return copy


def rules_of(folder: Path) -> dict:
    return yaml.safe_load((folder / "rules.yaml").read_text())


def write_rules(folder: Path, data) -> None:
    (folder / "rules.yaml").write_text(yaml.safe_dump(data, sort_keys=False))


@pytest.mark.parametrize("business", ["eventco", "shopco"])
def test_examples_have_rules_and_pass_check(business):
    k = load_knowledge(EXAMPLES / business)

    assert k.rules is not None
    assert k.interest_rules.rules
    assert check_knowledge(k) == []


def test_no_file_means_the_built_in_rules(folder):
    (folder / "rules.yaml").unlink()

    k = load_knowledge(folder)

    assert k.rules is None
    assert k.interest_rules == BUILTIN_RULES
    assert check_knowledge(k) == []


def test_a_rule_naming_an_unknown_signal(folder):
    data = rules_of(folder)
    data["rules"].append(
        {"level": "warm", "reason": "Asked about parking", "when": {"signals": ["asked_parking"]}}
    )
    write_rules(folder, data)

    assert check_knowledge(load_knowledge(folder)) == [
        "rules.yaml: rule 7 ('Asked about parking') names signal 'asked_parking', which isn't "
        "listed in signals.yaml"
    ]


def test_the_built_in_rules_need_their_signals_listed(folder):
    (folder / "rules.yaml").unlink()
    signals = yaml.safe_load((folder / "signals.yaml").read_text())
    (folder / "signals.yaml").write_text(
        yaml.safe_dump([s for s in signals if s["id"] != "wants_a_call"], sort_keys=False)
    )

    assert check_knowledge(load_knowledge(folder)) == [
        "the built-in interest rules (no rules.yaml): rule 3 ('Asked for a call') names signal "
        "'wants_a_call', which isn't listed in signals.yaml"
    ]


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["rules"][0].update(level="hot"),
        lambda d: d["rules"][0].update(when={}),
        lambda d: d["rules"][0].update(when={"strength": "clear", "quiet_for_days": 3}),
        lambda d: d["rules"][0].update(reason=""),
        lambda d: d.pop("otherwise"),
        lambda d: d["rules"][0]["when"].update(quiet_for_days=0),
    ],
)
def test_a_rule_that_doesnt_fit(folder, change):
    data = rules_of(folder)
    change(data)
    write_rules(folder, data)

    with pytest.raises(KnowledgeError) as caught:
        load_knowledge(folder)

    assert all(e.startswith("rules.yaml") for e in caught.value.errors)


def test_rules_that_arent_a_mapping(folder):
    write_rules(folder, [{"level": "warm"}])

    with pytest.raises(KnowledgeError) as caught:
        load_knowledge(folder)

    assert caught.value.errors == [
        "rules.yaml: should be a set of 'field: value' lines (rules, otherwise)"
    ]
