"""The setup agent with a stubbed model: the tools only read, a proposal comes back as file diffs
that pass `wingman check`, one that fails is retried once and then kept with its problems, and a
folder with no templates still gets a path, with every standard template listed as a gap."""

import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx
import pytest
import yaml

from wingman_leads.assistant.models import DraftingChoice
from wingman_leads.knowledge.loader import read_folder
from wingman_leads.setup_agent.agent import SETUP_TOOLS, run_setup
from wingman_leads.setup_agent.prompt import SETUP_PROMPT_VERSION

EXAMPLES = Path(__file__).parents[2] / "examples"
CHOICE = DraftingChoice("claude-opus-5-5", "high")


def _unlabelled(folder: Path) -> None:
    """Clear every purpose and source, as a fresh refresh from Meta leaves templates.yaml, and
    remove path.yaml: what the agent sees on a first run."""
    path = folder / "templates.yaml"
    data = yaml.safe_load(path.read_text())
    for t in data:
        t["purpose"] = None
        for v in t.get("variables", []):
            v["source"] = None
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    (folder / "path.yaml").unlink()


@pytest.fixture
def eventco(tmp_path):
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    _unlabelled(folder)
    return folder


def _digest(folder: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}


def _tool_use(name, tool_input, call_id):
    return SimpleNamespace(type="tool_use", id=call_id, name=name, input=tool_input)


def _response(*blocks, stop_reason="tool_use", model="claude-opus-5-5"):
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=None,
        content=[SimpleNamespace(type="thinking", thinking=""), *blocks],
        model=model,
        usage=SimpleNamespace(
            input_tokens=1000,
            output_tokens=500,
            cache_read_input_tokens=2000,
            cache_creation_input_tokens=None,
        ),
    )


class StubClient:
    """Stands in for ``anthropic.Anthropic``: replays queued responses, keeps each request."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        # The loop appends to its message list after each call; keep what was sent then.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _var(part, key, source):
    return {"part": part, "key": key, "source": source}


EVENTCO_TEMPLATES = [
    {
        "name": "event_welcome",
        "language": "en",
        "purpose": "welcome",
        "reason": "Greets a new lead and names the next evening.",
        "variables": [
            _var("body", "1", "lead.name"),
            _var("body", "2", "offering.name"),
            _var("body", "3", "offering.date"),
        ],
    },
    {
        "name": "event_payment_link",
        "language": "en",
        "purpose": "payment_link",
        "reason": "Sends the booking link with the price.",
        "variables": [
            _var("body", "1", "lead.name"),
            _var("body", "2", "offering.name"),
            _var("body", "3", "offering.payment_link"),
            _var("body", "4", "offering.price"),
        ],
    },
    {
        "name": "ticket_confirmation",
        "language": "en",
        "purpose": "confirmation",
        "reason": "Confirms the ticket after payment.",
        "variables": [
            _var("header", "1", "offering.name"),
            _var("body", "1", "lead.name"),
            _var("body", "2", "offering.date"),
            _var("body", "3", "offering.time"),
            _var("body", "4", "offering.location"),
            _var("button 1", "1", "given"),
        ],
    },
    {
        "name": "event_reminder",
        "language": "en",
        "purpose": "reminder",
        "reason": "Reminds a booked guest the day before.",
        "variables": [
            _var("body", "1", "offering.location"),
            _var("body", "2", "lead.name"),
            _var("body", "3", "offering.time"),
        ],
    },
]


def _stage(sid, name, kind, when, template=None, facts=(), reason="Fits the business."):
    return {
        "id": sid,
        "name": name,
        "kind": kind,
        "when": when,
        "template": template,
        "required_facts": list(facts),
        "reason": reason,
    }


EVENTCO_PATH = {
    "ending": "close",
    "confirmation_template": "ticket_confirmation",
    "events": [],
    "reason": "Guests book after a short call, then pay by link.",
    "stages": [
        _stage(
            "welcome",
            "Welcome",
            "assistant",
            {"event": "first_message", "signals": []},
            "event_welcome",
            ["offering.name", "offering.date"],
        ),
        _stage("call", "Call", "human", {"event": None, "signals": ["ready_to_book"]}),
        _stage(
            "payment",
            "Payment link",
            "assistant",
            {"event": "outcome_positive", "signals": []},
            "event_payment_link",
            ["offering.price", "offering.payment_link"],
        ),
        _stage(
            "ticket",
            "Ticket",
            "assistant",
            {"event": "payment_received", "signals": []},
            "ticket_confirmation",
        ),
    ],
}


def _proposal(templates=EVENTCO_TEMPLATES, path=EVENTCO_PATH):
    return {"summary": "EventCo closes on a call.", "templates": templates, "path": path}


def _run(client, folder, **kwargs):
    return run_setup(client, CHOICE, read_folder(folder), **kwargs)


def test_the_tools_only_read(eventco):
    before = _digest(eventco)
    client = StubClient(
        _response(
            _tool_use("list_templates", {}, "t1"),
            _tool_use("read_file", {"name": "business.md"}, "t2"),
            _tool_use("read_file", {"name": "../../etc/passwd"}, "t3"),
        ),
        _response(_tool_use("record_proposal", _proposal(), "t4")),
    )

    run = _run(client, eventco)

    assert _digest(eventco) == before
    assert {tool["name"] for tool in SETUP_TOOLS} == {
        "list_templates",
        "read_file",
        "record_proposal",
    }
    results = {r["tool_use_id"]: r for r in client.calls[1]["messages"][-1]["content"]}
    listed = json.loads(results["t1"]["content"])
    assert [t["name"] for t in listed] == [
        "event_welcome",
        "event_payment_link",
        "ticket_confirmation",
        "event_reminder",
    ]
    assert results["t2"]["content"] == (eventco / "business.md").read_text()
    assert results["t3"]["is_error"] is True
    assert "not a knowledge file" in results["t3"]["content"]
    assert run.error is None


def test_a_proposal_is_file_diffs_that_pass_check(eventco):
    client = StubClient(_response(_tool_use("record_proposal", _proposal(), "t1")))

    run = _run(client, eventco)

    assert run.error is None
    assert run.problems == []
    assert run.prompt_version == SETUP_PROMPT_VERSION
    assert run.model == "claude-opus-5-5"
    assert set(run.files) == {"templates.yaml", "path.yaml"}
    assert run.files["path.yaml"]["before"] is None
    path = yaml.safe_load(run.files["path.yaml"]["after"])
    assert [s["id"] for s in path["stages"]] == ["welcome", "call", "payment", "ticket"]
    assert "+  purpose: welcome" in run.diffs["templates.yaml"]
    assert "-  purpose: null" in run.diffs["templates.yaml"]
    assert run.diffs["path.yaml"].startswith("--- /dev/null")
    assert any("event_welcome" in r["what"] for r in run.reasons)
    assert any(r["what"] == "path.yaml" for r in run.reasons)
    # The reminder is pending on WhatsApp; a thank-you and a follow-up don't exist.
    assert {(g["purpose"], g["state"]) for g in run.gaps} == {
        ("reminder", "not_approved"),
        ("thank_you", "missing"),
        ("follow_up", "missing"),
    }
    assert (run.input_tokens, run.output_tokens, run.cache_read_tokens) == (1000, 500, 2000)
    # Opus 5.5: $4 in, $20 out, cache reads at a tenth of the input price, per million tokens.
    assert run.cost_usd == pytest.approx(0.004 + 0.010 + 0.0008)


def test_the_request_carries_the_prompt_tools_and_the_choice(eventco):
    client = StubClient(_response(_tool_use("record_proposal", _proposal(), "t1")))

    _run(client, eventco)

    request = client.calls[0]
    assert request["model"] == "claude-opus-5-5"
    assert request["output_config"] == {"effort": "high"}
    assert request["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert request["tools"] == SETUP_TOOLS
    assert "tool_choice" not in request
    assert request["fallbacks"] == "default"


def test_a_proposal_that_fails_check_is_retried_once_with_the_problems(eventco):
    unsent = {**EVENTCO_PATH, "confirmation_template": "no_such_template"}
    client = StubClient(
        _response(_tool_use("record_proposal", _proposal(path=unsent), "t1")),
        _response(_tool_use("record_proposal", _proposal(), "t2")),
    )

    run = _run(client, eventco)

    retry = client.calls[1]["messages"][-1]["content"][0]
    assert retry["is_error"] is True
    assert "no_such_template" in retry["content"]
    assert run.problems == []
    assert run.attempts == 2


def test_a_proposal_that_fails_twice_is_kept_with_its_problems(eventco):
    unsent = {**EVENTCO_PATH, "confirmation_template": "no_such_template"}
    client = StubClient(
        _response(_tool_use("record_proposal", _proposal(path=unsent), "t1")),
        _response(_tool_use("record_proposal", _proposal(path=unsent), "t2")),
    )

    run = _run(client, eventco)

    assert len(client.calls) == 2
    assert run.error is None
    assert run.attempts == 2
    assert any("no_such_template" in p for p in run.problems)
    assert "no_such_template" in run.files["path.yaml"]["after"]


def test_a_label_for_a_template_that_isnt_there_is_a_problem(eventco):
    ghost = {**EVENTCO_TEMPLATES[0], "name": "ghost"}
    client = StubClient(
        _response(_tool_use("record_proposal", _proposal(templates=[ghost]), "t1")),
        _response(_tool_use("record_proposal", _proposal(), "t2")),
    )

    run = _run(client, eventco)

    retry = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert "ghost (en) is not in templates.yaml" in retry
    assert run.problems == []


def test_a_proposal_of_the_wrong_shape_counts_as_an_attempt(eventco):
    client = StubClient(
        _response(_tool_use("record_proposal", {"summary": "x"}, "t1")),
        _response(_tool_use("record_proposal", _proposal(), "t2")),
    )

    run = _run(client, eventco)

    first = client.calls[1]["messages"][-1]["content"][0]
    assert first["is_error"] is True
    assert run.attempts == 2
    assert run.problems == []


def test_no_templates_still_gets_a_path_and_every_standard_template_is_a_gap(tmp_path):
    folder = tmp_path / "bare"
    shutil.copytree(EXAMPLES / "eventco", folder)
    (folder / "templates.yaml").unlink()
    (folder / "path.yaml").unlink()
    path = {
        "ending": "handoff",
        "confirmation_template": "booking_confirmation",
        "events": [],
        "reason": "No templates yet: the path names the ones to draft.",
        "stages": [
            _stage("welcome", "Welcome", "assistant", {"event": "first_message", "signals": []}),
            _stage("call", "Call", "human", {"event": None, "signals": ["ready_to_book"]}),
        ],
    }
    client = StubClient(
        _response(_tool_use("list_templates", {}, "t1")),
        _response(_tool_use("record_proposal", _proposal(templates=[], path=path), "t2")),
        _response(_tool_use("record_proposal", _proposal(templates=[], path=path), "t3")),
    )

    run = _run(client, folder)

    listed = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert json.loads(listed) == []
    assert set(run.files) == {"path.yaml"}
    assert yaml.safe_load(run.files["path.yaml"]["after"])["ending"] == "handoff"
    assert {g["purpose"] for g in run.gaps} == {
        "welcome",
        "payment_link",
        "confirmation",
        "thank_you",
        "reminder",
        "follow_up",
    }
    assert {g["state"] for g in run.gaps} == {"missing"}
    assert run.problems  # the confirmation template doesn't exist yet


def test_existing_ads_are_kept_in_the_proposed_path(tmp_path):
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    client = StubClient(_response(_tool_use("record_proposal", _proposal(), "t1")))

    run = _run(client, folder)

    after = yaml.safe_load(run.files["path.yaml"]["after"])
    assert after["ads"] == [{"ad_id": "120210000000001", "offering": "ev1"}]
    assert run.problems == []


def test_an_answer_without_a_proposal_is_an_error(eventco):
    text = SimpleNamespace(type="text", text="I think you should...")
    client = StubClient(_response(text, stop_reason="end_turn"))

    run = _run(client, eventco)

    assert run.error == "no_proposal"
    assert run.files == {}


def test_a_refusal_is_an_error(eventco):
    refused = _response(stop_reason="refusal")
    refused.stop_details = SimpleNamespace(category="cyber")
    client = StubClient(refused)

    run = _run(client, eventco)

    assert run.error == "refusal: cyber"


def test_an_api_error_is_an_error(eventco):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    client = StubClient(anthropic.APIConnectionError(request=request))

    run = _run(client, eventco)

    assert run.error == "api_error: APIConnectionError"


def test_a_run_that_never_records_stops(eventco, monkeypatch):
    monkeypatch.setattr("wingman_leads.setup_agent.agent.MAX_TURNS", 3)
    client = StubClient(*[_response(_tool_use("list_templates", {}, f"t{i}")) for i in range(3)])

    run = _run(client, eventco)

    assert len(client.calls) == 3
    assert run.error == "too_many_turns"


def test_a_template_left_out_of_the_proposal_is_a_problem(eventco):
    client = StubClient(
        _response(_tool_use("record_proposal", _proposal(templates=EVENTCO_TEMPLATES[:3]), "t1")),
        _response(_tool_use("record_proposal", _proposal(), "t2")),
    )

    run = _run(client, eventco)

    retry = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert "event_reminder (en) has no proposed purpose" in retry
    assert run.problems == []
    assert ("reminder", "not_approved") in {(g["purpose"], g["state"]) for g in run.gaps}


def test_offerings_fetched_from_an_api_can_be_read(eventco):
    (eventco / "offerings.yaml").unlink()
    fetched = b'[{"id": "ev1", "name": "Saturday Mixer", "status": "current"}]'
    client = StubClient(
        _response(_tool_use("read_file", {"name": "offerings.yaml"}, "t1")),
        # This folder's settings.yaml doesn't set offerings_url, so check fails and it retries.
        _response(_tool_use("record_proposal", _proposal(), "t2")),
        _response(_tool_use("record_proposal", _proposal(), "t3")),
    )

    _run(client, eventco, offerings_json=fetched)

    result = client.calls[1]["messages"][-1]["content"][0]
    assert "is_error" not in result
    assert "Saturday Mixer" in result["content"]
    assert "offerings_url" in result["content"]
