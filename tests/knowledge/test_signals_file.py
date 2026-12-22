"""signals.yaml (BW-75): the signals a business names, which the drafter reports and path.yaml
stages start on. Without the file, the six built-in signals."""

import shutil
from pathlib import Path

import pytest
import yaml

from wingman_leads.assistant.prompt import build_system_prompt
from wingman_leads.assistant.schema import DraftResult
from wingman_leads.knowledge.check import check_knowledge
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import BUILTIN_SIGNALS, KnowledgeError

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
BUILT_IN = [
    "interested",
    "ready_to_book",
    "objection",
    "not_interested",
    "asked_for_a_person",
    "wants_a_call",
]


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", copy)
    return copy


def write_signals(folder: Path, data) -> None:
    (folder / "signals.yaml").write_text(yaml.safe_dump(data, sort_keys=False))


def signals_of(folder: Path) -> list[dict]:
    return yaml.safe_load((folder / "signals.yaml").read_text())


def test_no_file_means_the_six_built_ins(folder):
    (folder / "signals.yaml").unlink()
    (folder / "rules.yaml").unlink()
    path = yaml.safe_load((folder / "path.yaml").read_text())
    path["stages"][1]["when"] = {"signals": ["interested"]}
    (folder / "path.yaml").write_text(yaml.safe_dump(path, sort_keys=False))

    k = load_knowledge(folder)

    assert [s.id for s in k.signals] == BUILT_IN
    assert k.signal("objection").kinds == ["price", "timing", "safety", "other"]
    assert check_knowledge(k) == []


def test_the_built_ins_ask_the_model_what_it_was_asked_before():
    schema = DraftResult.request_schema(BUILTIN_SIGNALS)

    signal = schema["$defs"]["Signal"]["properties"]
    assert signal["type"] == {"type": "string", "enum": BUILT_IN}
    assert signal["kind"] == {
        "anyOf": [
            {"type": "string", "enum": ["price", "timing", "safety", "other"]},
            {"type": "null"},
        ]
    }


def test_examples_list_their_path_signals_and_pass_check():
    for business in ("eventco", "shopco"):
        k = load_knowledge(EXAMPLES / business)
        ids = [s.id for s in k.signals]
        assert ids[:6] == BUILT_IN
        assert {sig for stage in k.path.stages for sig in stage.when.signals} <= set(ids)
        assert check_knowledge(k) == []


def test_a_custom_signal_is_requested_from_the_model(folder):
    write_signals(
        folder,
        [
            *signals_of(folder),
            {
                "id": "asked_parking",
                "description": "asks where to park",
                "kinds": ["car", "bike"],
            },
        ],
    )
    k = load_knowledge(folder)

    schema = DraftResult.request_schema(k.signals)
    signal = schema["$defs"]["Signal"]["properties"]
    assert "asked_parking" in signal["type"]["enum"]
    assert signal["kind"]["anyOf"][0]["enum"] == [
        "price",
        "timing",
        "safety",
        "other",
        "car",
        "bike",
    ]
    prompt = build_system_prompt(k)
    assert "- asked_parking: asks where to park (kind: car, bike)" in prompt
    assert "- asked_venue: asks where the event is or how to get there" in prompt


def test_a_path_signal_that_isnt_listed(folder):
    write_signals(folder, [s for s in signals_of(folder) if s["id"] != "asked_venue"])

    assert (
        "path.yaml: stage 'engaged' starts on signal 'asked_venue', which isn't listed in "
        "signals.yaml; add it there"
    ) in check_knowledge(load_knowledge(folder))


def test_signal_ids_are_unique(folder):
    write_signals(folder, [*signals_of(folder), {"id": "interested", "description": "again"}])

    with pytest.raises(KnowledgeError) as caught:
        load_knowledge(folder)

    assert caught.value.errors == ["signals.yaml: id 'interested' is used more than once"]


@pytest.mark.parametrize(
    "entry",
    [
        {"id": "Asked Price", "description": "x"},  # not lowercase with underscores
        {"id": "asked_price"},  # no description
        {"id": "asked_price", "description": "x", "kinds": ["a_kind_that_is_far_too_long"]},
        {"id": "asked_price", "description": "x", "colour": "red"},
    ],
)
def test_a_signal_that_doesnt_fit(folder, entry):
    write_signals(folder, [entry])

    with pytest.raises(KnowledgeError) as caught:
        load_knowledge(folder)

    assert all(e.startswith("signals.yaml") for e in caught.value.errors)


def test_signals_change_the_knowledge_version(folder):
    before = load_knowledge(folder).version
    write_signals(folder, signals_of(folder)[:-1] + [{"id": "asked_who_comes", "description": "y"}])

    assert load_knowledge(folder).version != before
