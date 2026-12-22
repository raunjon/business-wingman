from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from wingman_leads.assistant.schema import DraftOutcome, DraftResult, HistoryItem

VALID = {
    "categories": ["price"],
    "reply": "It's ₹1500.",
    "citations": ["offering:ev1"],
    "confidence": "high",
    "needs_human": False,
    "needs_human_reason": "",
    "language": "en",
}


def test_draft_result_round_trips_json():
    result = DraftResult(**VALID)

    assert DraftResult.model_validate_json(result.model_dump_json()) == result


def test_draft_result_rejects_unknown_fields():
    with pytest.raises(ValidationError):
        DraftResult(**VALID, mood="cheerful")


@pytest.mark.parametrize(("field", "value"), [("confidence", "certain"), ("language", "hi")])
def test_draft_result_rejects_values_outside_the_choices(field, value):
    with pytest.raises(ValidationError):
        DraftResult(**{**VALID, field: value})


def test_draft_result_schema_is_closed_and_requires_every_field():
    # Structured output needs a closed schema with every property required.
    schema = DraftResult.request_schema()

    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(VALID) | {"signals", "offering"}
    signal = schema["$defs"]["Signal"]
    assert signal["additionalProperties"] is False
    assert set(signal["required"]) == {"type", "strength", "objection", "quote"}


def test_signals_default_to_none_and_are_checked():
    assert DraftResult(**VALID).signals == []
    result = DraftResult(
        **VALID,
        signals=[{"type": "ready_to_book", "strength": "clear", "objection": None, "quote": "x"}],
    )
    assert result.signals[0].type == "ready_to_book"
    with pytest.raises(ValidationError):
        DraftResult(
            **VALID,
            signals=[{"type": "ready", "strength": "clear", "objection": None, "quote": "x"}],
        )


def test_outcome_defaults_token_counts_to_zero():
    outcome = DraftOutcome(result=None, error="refusal: cyber", model="m", prompt_version="v")

    assert (outcome.input_tokens, outcome.output_tokens) == (0, 0)
    assert (outcome.cache_read_tokens, outcome.cache_write_tokens) == (0, 0)


def test_history_item():
    item = HistoryItem(
        direction="in", text=None, kind="other", at=datetime(2026, 12, 16, tzinfo=UTC)
    )

    assert item.text is None
