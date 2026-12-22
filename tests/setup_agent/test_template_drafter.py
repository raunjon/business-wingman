"""Drafting a missing template (BW-69) with a stubbed model: a gap produces a draft that passes
Meta's rules; a draft that breaks them goes back once with the problems; the owner's note and the
draft it is about reach the model when regenerating."""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from wingman_leads.assistant.models import DraftingChoice
from wingman_leads.knowledge.loader import read_folder
from wingman_leads.setup_agent.drafter import DRAFT_TOOLS, draft_template
from wingman_leads.setup_agent.drafts import Draft, check_draft

EXAMPLES = Path(__file__).parents[2] / "examples"
CHOICE = DraftingChoice("claude-haiku-5-5", "medium")


@pytest.fixture
def eventco(tmp_path):
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    return read_folder(folder)


GOOD = {
    "name": "event_thank_you",
    "language": "en",
    "category": "marketing",
    "category_reason": "It thanks a guest and invites them back, which Meta counts as marketing.",
    "header": "",
    "body": "Hi {{1}}, thank you for coming to {{2}}! We'd love to see you at the next one.",
    "footer": "",
    "buttons": [{"type": "quick_reply", "text": "Next event?", "url": None, "phone_number": None}],
    "variables": [
        {"part": "body", "key": "1", "example": "Asha", "source": "lead.name"},
        {"part": "body", "key": "2", "example": "Saturday Mixer", "source": "offering.name"},
    ],
}
BAD = {**GOOD, "name": "Event Thank You", "body": "{{1}}, thank you for coming to {{2}}!"}


def _call(tool_input, call_id="t1"):
    return SimpleNamespace(type="tool_use", id=call_id, name="record_draft", input=tool_input)


def _response(*blocks, stop_reason="tool_use", details=None):
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=details,
        content=list(blocks),
        model="claude-haiku-5-5",
        usage=SimpleNamespace(
            input_tokens=2000,
            output_tokens=400,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )


class StubClient:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.replies.pop(0)


def test_a_gap_produces_a_draft_that_passes_the_rules(eventco):
    client = StubClient(_response(_call(GOOD)))

    run = draft_template(client, CHOICE, eventco, "thank_you")

    assert run.error is None
    assert run.problems == []
    assert run.draft == GOOD
    assert check_draft(Draft.model_validate(run.draft)) == []
    assert run.attempts == 1
    assert run.cost_usd is not None and run.cost_usd > 0
    # The business's own words reach the model, so the draft can take their tone.
    turn = client.calls[0]["messages"][0]["content"]
    assert "thank_you" in turn
    assert "business.md" in turn and "event_welcome" in turn
    assert client.calls[0]["tools"] == DRAFT_TOOLS
    assert DRAFT_TOOLS[0]["strict"] is True


def test_a_draft_that_breaks_the_rules_goes_back_once_with_the_problems(eventco):
    client = StubClient(_response(_call(BAD)), _response(_call(GOOD, "t2")))

    run = draft_template(client, CHOICE, eventco, "thank_you")

    assert run.problems == []
    assert run.draft == GOOD
    assert run.attempts == 2
    result = client.calls[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True
    assert "lowercase" in result["content"]
    assert "start or end" in result["content"]


def test_a_second_failing_draft_is_kept_with_its_problems(eventco):
    client = StubClient(_response(_call(BAD)), _response(_call(BAD, "t2")))

    run = draft_template(client, CHOICE, eventco, "thank_you")

    assert run.draft == BAD
    assert any("lowercase" in p for p in run.problems)
    assert run.attempts == 2


def test_an_existing_template_name_is_a_problem(eventco):
    taken = {**GOOD, "name": "event_welcome"}
    client = StubClient(_response(_call(taken)), _response(_call(GOOD, "t2")))

    run = draft_template(client, CHOICE, eventco, "thank_you")

    assert "already exists" in client.calls[1]["messages"][-1]["content"][0]["content"]
    assert run.draft["name"] == "event_thank_you"


def test_regenerating_sends_the_draft_and_the_owners_note(eventco):
    client = StubClient(_response(_call(GOOD)))

    draft_template(
        client, CHOICE, eventco, "thank_you", previous=BAD, note="shorter, mention the venue"
    )

    turn = client.calls[0]["messages"][0]["content"]
    assert "shorter, mention the venue" in turn
    assert json.dumps(BAD["body"]) in turn


def test_a_refusal_or_no_draft_is_an_error_not_an_exception(eventco):
    refused = draft_template(
        StubClient(_response(stop_reason="refusal", details=SimpleNamespace(category="cyber"))),
        CHOICE,
        eventco,
        "thank_you",
    )
    assert refused.error == "refusal: cyber"
    assert refused.draft is None

    silent = draft_template(
        StubClient(
            _response(SimpleNamespace(type="text", text="Here you go"), stop_reason="end_turn")
        ),
        CHOICE,
        eventco,
        "thank_you",
    )
    assert silent.error == "no_draft"
