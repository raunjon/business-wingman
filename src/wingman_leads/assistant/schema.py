"""The contract between drafting and checking: what a draft says, and how drafting went."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


class DraftResult(BaseModel):
    """One drafted reply, as the model returns it (structured output) and the checks read it.

    Every field is required and no others are allowed, so the JSON schema is closed.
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


class HistoryItem(BaseModel):
    """One message of the conversation, as the drafter sees it."""

    direction: Literal["in", "out"]
    text: str | None
    kind: Literal["text", "other"]
    at: datetime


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
