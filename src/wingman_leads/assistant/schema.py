"""The contract between drafting and checking: what a draft says, and how drafting went."""

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from wingman_leads.assistant.claude import PaidBy

if TYPE_CHECKING:
    from wingman_leads.knowledge.models import SignalDef

SignalStrength = Literal["weak", "clear"]


class Signal(BaseModel):
    """Something the model noticed about the lead, with the lead's own words as evidence."""

    model_config = ConfigDict(extra="forbid")

    # A signal id from the knowledge folder's signals.yaml (or the built-ins without one); the
    # request's schema lists them (see `request_schema`), and core/signals.py drops any other.
    type: str
    strength: SignalStrength
    # What the signal is about, from that signal's kinds (objection: price); null otherwise.
    kind: str | None
    # The lead's words, copied exactly from one of their messages.
    quote: str


class DraftResult(BaseModel):
    """One drafted reply, as the model returns it (structured output) and the checks read it.

    No other fields are allowed, so the JSON schema is closed; every field is required in the
    schema sent to the model (`request_schema`).
    """

    model_config = ConfigDict(extra="forbid")

    # Category ids from the knowledge folder's categories.yaml, or "other".
    categories: list[str]
    reply: str
    # Entry ids (``offering:ev1``, ``faq:parking``) for every fact the reply uses.
    citations: list[str]
    # How sure the model is that the reply fully and correctly answers the lead.
    confidence: Literal["high", "medium", "low"]
    needs_human: bool
    # Why a person should answer; empty when ``needs_human`` is false.
    needs_human_reason: str
    language: Literal["en", "other"]
    # What the model noticed about the lead (BW-37). Defaults to none so older stored results
    # and tests still parse; the request's schema still requires it (see `request_schema`).
    signals: list[Signal] = Field(default_factory=list)
    # The id of the offering the lead is asking about, or None when it isn't clear (BW-74).
    # A suggestion until the owner confirms it; defaults to None as `signals` does.
    offering: str | None = None

    @classmethod
    def request_schema(cls, signals: "Sequence[SignalDef]" = ()) -> dict:
        """The JSON schema sent for structured output: closed, every property required, with a
        signal's type and kind limited to the business's `signals` (signals.yaml)."""
        schema = cls.model_json_schema()
        schema["required"] = list(schema["properties"])
        properties = schema["$defs"]["Signal"]["properties"]
        ids = [s.id for s in signals]
        if ids:
            properties["type"] = {"type": "string", "enum": ids}
        kinds = list(dict.fromkeys(kind for s in signals for kind in s.kinds))
        properties["kind"] = (
            {"anyOf": [{"type": "string", "enum": kinds}, {"type": "null"}]}
            if kinds
            else {"type": "null"}
        )
        return schema


class HistoryItem(BaseModel):
    """One message of the conversation, as the drafter sees it."""

    direction: Literal["in", "out"]
    text: str | None
    kind: Literal["text", "other"]
    at: datetime


class StatusEvent(BaseModel):
    """Something the business's system (or the Desk) recorded for the lead: a payment, a
    cancellation, or one of the path's own events, by its event name."""

    name: str
    at: datetime


class StatusOutcome(BaseModel):
    """How the latest call went, in the Desk's words (No answer), with the owner's reason."""

    outcome: str
    reason: str
    at: datetime


class LeadStatus(BaseModel):
    """Where the lead is, as the drafter sees it (BW-93): read from the stage, lead events,
    outcomes and conversions at drafting time (core/lead_status.py). Nothing here is stored."""

    # The stage's name from path.yaml, and when the lead entered it.
    stage: str | None = None
    stage_since: datetime | None = None
    # The latest events, oldest first.
    events: list[StatusEvent] = []
    outcome: StatusOutcome | None = None
    # When the lead converted for the offering it is on now.
    converted_at: datetime | None = None

    def empty(self) -> bool:
        return (
            self.stage is None
            and not self.events
            and self.outcome is None
            and self.converted_at is None
        )


class DraftOutcome(BaseModel):
    """What one drafting attempt produced: a result, or an error saying why there is none."""

    result: DraftResult | None
    error: str | None
    model: str
    prompt_version: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # Each response's usage, one per attempt (`core.spend.response_usage`), for the spend
    # ledger (BW-85).
    calls: list[dict] = []
    # Whose key the calls were made with (BW-125).
    paid_by: PaidBy = "host"
