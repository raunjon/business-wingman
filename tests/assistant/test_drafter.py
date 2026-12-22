from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from wingman_leads.assistant.drafter import ClaudeDrafter, Drafter, FakeDrafter
from wingman_leads.assistant.models import DraftingChoice
from wingman_leads.assistant.prompt import PROMPT_VERSION, build_system_prompt
from wingman_leads.assistant.schema import DraftResult, HistoryItem
from wingman_leads.knowledge.loader import load_knowledge

EVENTCO = Path(__file__).parents[2] / "examples" / "eventco"
NOW = datetime(2026, 12, 16, 4, 30, tzinfo=UTC)
HISTORY = [HistoryItem(direction="in", text="when is the next one?", kind="text", at=NOW)]
VALID = DraftResult(
    categories=["date_venue"],
    reply="Our next evening is Sat 19 Dec at 7 PM.",
    citations=["offering:ev1"],
    confidence="high",
    needs_human=False,
    needs_human_reason="",
    language="en",
)


@pytest.fixture(scope="module")
def k():
    return load_knowledge(EVENTCO)


def _response(text=None, *, stop_reason="end_turn", category=None, model="claude-opus-5-5"):
    content = [SimpleNamespace(type="thinking", thinking="")]
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=SimpleNamespace(category=category) if stop_reason == "refusal" else None,
        content=content,
        model=model,
        usage=SimpleNamespace(
            input_tokens=120,
            output_tokens=80,
            cache_read_input_tokens=3000,
            cache_creation_input_tokens=None,
        ),
    )


class StubClient:
    """Stands in for ``anthropic.Anthropic``: replays queued responses or raises queued errors."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _drafter(client, model="claude-opus-5-5", effort="medium"):
    return ClaudeDrafter(client, lambda: DraftingChoice(model, effort))


def test_valid_answer_is_parsed_and_tokens_counted(k):
    client = StubClient(_response(VALID.model_dump_json()))
    outcome = _drafter(client).draft(k, HISTORY, NOW)

    assert outcome.result == VALID
    assert outcome.error is None
    assert outcome.model == "claude-opus-5-5"
    assert outcome.prompt_version == PROMPT_VERSION
    assert (outcome.input_tokens, outcome.output_tokens) == (120, 80)
    assert (outcome.cache_read_tokens, outcome.cache_write_tokens) == (3000, 0)


def test_request_uses_caching_fallbacks_effort_and_schema(k):
    client = StubClient(_response(VALID.model_dump_json()))
    _drafter(client).draft(k, HISTORY, NOW, offering_id="offering:ev1")

    call = client.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["fallbacks"] == "default"
    assert call["system"] == [
        {
            "type": "text",
            "text": build_system_prompt(k),
            "cache_control": {"type": "ephemeral"},
        }
    ]
    assert call["output_config"]["effort"] == "medium"
    assert call["output_config"]["format"] == {
        "type": "json_schema",
        "schema": DraftResult.request_schema(k.signals),
    }
    [message] = call["messages"]
    assert message["role"] == "user"
    assert message["content"].startswith("Current local time: Wed 16 Dec 2026, 10:00 AM\n")
    assert "This lead is asking about offering:ev1." in message["content"]
    assert "[lead] when is the next one?" in message["content"]


def test_invalid_then_valid_succeeds_on_retry(k):
    client = StubClient(_response('{"reply": "hi"}'), _response(VALID.model_dump_json()))
    outcome = _drafter(client).draft(k, HISTORY, NOW)

    assert outcome.result == VALID
    assert len(client.calls) == 2
    # Both calls are billed, so both are counted.
    assert outcome.input_tokens == 240


@pytest.mark.parametrize(
    "first, second",
    [
        ("not json", "{}"),
        ('{"reply": "hi"}', None),  # no text block at all on the retry
        (VALID.model_dump_json()[:-10], VALID.model_dump_json()[:-10]),  # cut off at max_tokens
    ],
)
def test_invalid_twice_needs_a_human(k, first, second):
    client = StubClient(_response(first), _response(second))
    outcome = _drafter(client).draft(k, HISTORY, NOW)

    assert outcome.result is None
    assert outcome.error == "invalid_output"
    assert len(client.calls) == 2


@pytest.mark.parametrize("category, error", [("cyber", "refusal: cyber"), (None, "refusal")])
def test_refusal_needs_a_human_with_the_category(k, category, error):
    client = StubClient(_response(None, stop_reason="refusal", category=category))
    outcome = _drafter(client).draft(k, HISTORY, NOW)

    assert outcome.result is None
    assert outcome.error == error
    assert len(client.calls) == 1, "a refusal is not retried"
    assert outcome.input_tokens == 120


def test_answer_served_by_a_fallback_model_records_that_model(k):
    client = StubClient(_response(VALID.model_dump_json(), model="claude-opus-4-8"))
    outcome = _drafter(client).draft(k, HISTORY, NOW)

    assert outcome.result == VALID
    assert outcome.model == "claude-opus-4-8"


_REQUEST = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


@pytest.mark.parametrize(
    "error, expected",
    [
        (anthropic.APITimeoutError(request=_REQUEST), "api_error: APITimeoutError"),
        (anthropic.APIConnectionError(request=_REQUEST), "api_error: APIConnectionError"),
        (
            anthropic.InternalServerError(
                "overloaded", response=httpx.Response(529, request=_REQUEST), body=None
            ),
            "api_error: InternalServerError",
        ),
        (
            anthropic.BadRequestError(
                "bad", response=httpx.Response(400, request=_REQUEST), body=None
            ),
            "api_error: BadRequestError",
        ),
    ],
)
def test_api_error_or_timeout_needs_a_human(k, error, expected):
    client = StubClient(error)
    outcome = _drafter(client).draft(k, HISTORY, NOW)

    assert outcome.result is None
    assert outcome.error == expected
    assert outcome.model == "claude-opus-5-5"
    assert outcome.prompt_version == PROMPT_VERSION


def test_api_error_on_the_retry_keeps_the_first_calls_tokens(k):
    client = StubClient(_response("not json"), anthropic.APITimeoutError(request=_REQUEST))
    outcome = _drafter(client).draft(k, HISTORY, NOW)

    assert outcome.error == "api_error: APITimeoutError"
    assert outcome.input_tokens == 120


def test_conversation_text_is_never_logged(k, caplog):
    caplog.set_level("DEBUG")
    client = StubClient(_response("not json"), _response(None, stop_reason="refusal"))
    _drafter(client).draft(k, HISTORY, NOW)

    assert "when is the next one" not in caplog.text


def test_fake_drafter_returns_queue_in_order_then_a_holding_draft(k):
    fake = FakeDrafter([VALID, "refusal: cyber"])
    first = fake.draft(k, HISTORY, NOW)
    second = fake.draft(k, HISTORY, NOW, offering_id="offering:ev1")
    third = fake.draft(k, [], NOW)

    assert first.result == VALID and first.error is None
    assert second.result is None and second.error == "refusal: cyber"
    assert third.result is not None
    assert third.result.needs_human is True
    assert third.result.categories == ["other"]
    assert fake.calls == [HISTORY, HISTORY, []]
    assert {o.prompt_version for o in (first, second, third)} == {PROMPT_VERSION}
    assert {o.model for o in (first, second, third)} == {"fake"}


def test_both_drafters_satisfy_the_protocol():
    assert isinstance(FakeDrafter([]), Drafter)
    assert isinstance(_drafter(StubClient()), Drafter)


def test_haiku_requests_ask_for_no_server_side_fallback(k):
    """Claude Haiku 5.5 has no server-side fallback; its requests don't ask for one."""
    client = StubClient(_response(VALID.model_dump_json(), model="claude-haiku-5-5"))
    outcome = _drafter(client, model="claude-haiku-5-5", effort="low").draft(k, HISTORY, NOW)

    call = client.calls[0]
    assert call["model"] == "claude-haiku-5-5"
    assert "fallbacks" not in call and "betas" not in call
    assert call["output_config"]["effort"] == "low"
    assert outcome.model == "claude-haiku-5-5"


def test_model_and_effort_are_asked_for_on_every_draft(k):
    """A choice changed between drafts (on the Settings page) applies to the next one."""
    choices = iter(
        [DraftingChoice("claude-opus-5-5", "high"), DraftingChoice("claude-haiku-5-5", "low")]
    )
    client = StubClient(_response(VALID.model_dump_json()), _response(VALID.model_dump_json()))
    drafter = ClaudeDrafter(client, lambda: next(choices))

    drafter.draft(k, HISTORY, NOW)
    drafter.draft(k, HISTORY, NOW)

    assert [(c["model"], c["output_config"]["effort"]) for c in client.calls] == [
        ("claude-opus-5-5", "high"),
        ("claude-haiku-5-5", "low"),
    ]
