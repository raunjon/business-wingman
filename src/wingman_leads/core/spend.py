"""Claude spend (BW-85): every call Wingman makes to Claude is one `claude_calls` row with its
tokens and list-price cost, recorded against the API key that caused it.

- A draft counts against the key that passed in the message it answers
  (`POST /api/messages/inbound` stores the key on the message).
- A call the API asks for directly (an opening line, a setup run, a template draft, trying
  the knowledge draft) counts against the calling key: the route passes
  `request.state.api_key`.
- Everything else (the dashboard, Cloud API and simulator leads, the CLI) is Wingman itself,
  with no key.

A call that used no tokens (the fake drafter, a request that failed before Claude answered) is
not recorded: it cost nothing.

Each call says who paid for it (BW-125): the workspace's own key or the host's (`paid_by` on what
describes the call), which the host bills by and the monthly cap counts (`core/claude_accounts.py`).
"""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.assistant.models import supported_model
from wingman_leads.db.models import ClaudeCall, Draft, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace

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
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> ClaudeCall | None:
    """Add the call `usage` describes (it has `model`, the four token counts, and
    `paid_by` when it isn't the host); not committed. None when it used no tokens."""
    tokens = (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    )
    if not any(tokens):
        return None
    call = ClaudeCall(
        workspace_id=workspace_id,
        api_key_id=api_key_id,
        kind=kind,
        ref_id=ref_id,
        model=usage.model,
        input_tokens=tokens[0],
        output_tokens=tokens[1],
        cache_read_tokens=tokens[2],
        cache_write_tokens=tokens[3],
        paid_by=getattr(usage, "paid_by", "host"),
        cost_usd=list_price(usage.model, *tokens),
        at=at,
        day=at.date(),
    )
    session.add(call)
    return call


def response_usage(response: Any, model: str) -> dict[str, Any]:
    """One response's usage, for a run's `calls`: the model that answered (a fallback may have
    taken over from `model`) and its four token counts."""
    usage = response.usage
    return {
        "model": getattr(response, "model", None) or model,
        "input_tokens": usage.input_tokens or 0,
        "output_tokens": usage.output_tokens or 0,
        "cache_read_tokens": getattr(usage, "cache_read_input_tokens", None) or 0,
        "cache_write_tokens": getattr(usage, "cache_creation_input_tokens", None) or 0,
    }


def record_run(
    session: Session,
    run: Any,
    *,
    kind: str,
    at: datetime,
    api_key_id: int | None = None,
    ref_id: int | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> list[ClaudeCall]:
    """One row per Claude response the run got (`run.calls`: a setup run's tool turns, a
    draft's retries), so the call count is the real number of calls. A run that kept no
    per-response usage is recorded from its totals, as one call. Not committed."""
    paid_by = getattr(run, "paid_by", "host")
    calls = getattr(run, "calls", None) or []
    parts = [SimpleNamespace(paid_by=paid_by, **c) for c in calls] or [run]
    recorded = (
        record(
            session,
            part,
            kind=kind,
            at=at,
            api_key_id=api_key_id,
            ref_id=ref_id,
            workspace_id=workspace_id,
        )
        for part in parts
    )
    return [call for call in recorded if call is not None]


def for_draft(session: Session, draft: Draft, outcome: Any, at: datetime) -> list[ClaudeCall]:
    """Price the draft's calls and record them against the key that passed in the message it
    answers. The draft's cost is the sum of its calls, each at its own model's price (retries
    can be answered by another model); None if any call's model isn't listed. Flushes, for the
    draft's id."""
    session.flush()
    if outcome is None:  # a message that isn't text: no call
        draft.cost_usd = None
        return []
    key = session.scalar(
        for_workspace(select(Message.api_key_id), Message, draft.workspace_id).where(
            Message.id == draft.covers_up_to_message_id
        )
    )
    calls = record_run(
        session,
        outcome,
        kind="draft",
        at=at,
        api_key_id=key,
        ref_id=draft.id,
        workspace_id=draft.workspace_id,
    )
    if calls:
        costs = [c.cost_usd for c in calls]
        draft.cost_usd = None if None in costs else sum(costs)
    else:
        draft.cost_usd = list_price(
            draft.model,
            draft.input_tokens,
            draft.output_tokens,
            draft.cache_read_tokens,
            draft.cache_write_tokens,
        )
    return calls
