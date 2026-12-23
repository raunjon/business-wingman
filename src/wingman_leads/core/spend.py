"""Claude spend (BW-85): every call Wingman makes to Claude is one `claude_calls` row with its
tokens and list-price cost, recorded against the API key that caused it.

- A draft counts against the key that passed in the message it answers
  (`POST /api/messages/inbound` stores the key on the message).
- A call the API asks for directly (an opening line, a setup run, a template draft) counts
  against the calling key: the route passes `request.state.api_key`.
- Everything else (the dashboard, Cloud API and simulator leads, the CLI) is Wingman itself,
  with no key.

A call that used no tokens (the fake drafter, a request that failed before Claude answered) is
not recorded: it cost nothing.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.assistant.models import supported_model
from wingman_leads.db.models import ClaudeCall, Draft, Message

_MILLION = Decimal(1_000_000)


def list_price(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float | None:
    """What a call cost at list price, or None for a model Wingman doesn't list. Cache reads
    cost 0.1x input, writes 1.25x."""
    listed = supported_model(model)
    if listed is None:
        return None
    cost = (
        input_tokens * listed.input_price
        + output_tokens * listed.output_price
        + cache_read_tokens * listed.input_price * Decimal("0.1")
        + cache_write_tokens * listed.input_price * Decimal("1.25")
    ) / _MILLION
    return float(cost)


def record(
    session: Session,
    usage: Any,
    *,
    kind: str,
    at: datetime,
    api_key_id: int | None = None,
    ref_id: int | None = None,
) -> ClaudeCall | None:
    """Add the call `usage` describes (it has `model` and the four token counts); not
    committed. None when it used no tokens."""
    tokens = (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    )
    if not any(tokens):
        return None
    call = ClaudeCall(
        api_key_id=api_key_id,
        kind=kind,
        ref_id=ref_id,
        model=usage.model,
        input_tokens=tokens[0],
        output_tokens=tokens[1],
        cache_read_tokens=tokens[2],
        cache_write_tokens=tokens[3],
        cost_usd=list_price(usage.model, *tokens),
        at=at,
        day=at.date(),
    )
    session.add(call)
    return call


def for_draft(session: Session, draft: Draft, at: datetime) -> ClaudeCall | None:
    """Price the draft's call and record it against the key that passed in the message it
    answers. Flushes, for the draft's id."""
    draft.cost_usd = list_price(
        draft.model,
        draft.input_tokens,
        draft.output_tokens,
        draft.cache_read_tokens,
        draft.cache_write_tokens,
    )
    session.flush()
    key = session.scalar(
        select(Message.api_key_id).where(Message.id == draft.covers_up_to_message_id)
    )
    return record(session, draft, kind="draft", at=at, api_key_id=key, ref_id=draft.id)
