"""Signals: what the drafter noticed about a lead, kept only with the lead's own words.

Only the signals the business lists in signals.yaml (or the built-ins without one) are kept, and
a signal's kind only when that signal lists it (BW-75).

A signal's quote must appear in one of the lead's text messages (ignoring case, spacing and
curly quotes), or the signal is dropped, as the fact checks drop invented prices. Each kept
signal names the newest message its quote is in. A signal is stored only when it is new for
the lead or differs from the lead's latest signal of that type (strength or kind), so
the latest row per type is the lead's current view and an unchanged signal is never repeated.
Storing one emits `lead.insight` (core/events.py).
"""

import re
import unicodedata
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wingman_leads.assistant.schema import Signal
from wingman_leads.db.models import LeadSignal, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.models import BUILTIN_SIGNALS, SignalDef

# How far back a quote is looked for: the messages the drafter sees, with room to spare.
QUOTE_LOOKBACK = 100
# A quote this short ("ok", "yes") proves nothing about what the lead meant.
MIN_QUOTE_CHARS = 3

_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'})


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_QUOTES).casefold()
    return re.sub(r"\s+", " ", text).strip()


def verified(
    session: Session,
    lead_id: int,
    up_to_message_id: int,
    signals: list[Signal],
    listed: Sequence[SignalDef] = BUILTIN_SIGNALS,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> list[tuple[Signal, int]]:
    """The listed signals whose quote is in the lead's text messages up to `up_to_message_id`,
    each with the newest such message's id. One per type: the first the model gave."""
    messages = session.execute(
        for_workspace(select(Message.id, Message.body), Message, workspace_id)
        .where(
            Message.lead_id == lead_id,
            Message.direction == "in",
            Message.kind == "text",
            Message.id <= up_to_message_id,
        )
        .order_by(Message.id.desc())
        .limit(QUOTE_LOOKBACK)
    ).all()
    return checked(signals, [(m.id, m.body or "") for m in messages], listed)


def checked(
    signals: list[Signal],
    messages: list[tuple[int, str]],
    listed: Sequence[SignalDef] = BUILTIN_SIGNALS,
) -> list[tuple[Signal, int]]:
    """The signals of a `listed` type whose quote is in one of `messages` (id, the lead's text;
    newest first), each with the first such message's id. One per type: the first the model
    gave. A kind the signal doesn't list is cleared."""
    kinds = {s.id: s.kinds for s in listed}
    bodies = [(mid, normalise(body)) for mid, body in messages]
    kept: list[tuple[Signal, int]] = []
    seen: set[str] = set()
    for signal in signals:
        quote = normalise(signal.quote.strip(" \"'"))
        if signal.type not in kinds or signal.type in seen or len(quote) < MIN_QUOTE_CHARS:
            continue
        found = next((mid for mid, body in bodies if quote in body), None)
        if found is None:
            continue
        seen.add(signal.type)
        if signal.kind not in kinds[signal.type]:
            signal = signal.model_copy(update={"kind": None})
        kept.append((signal, found))
    return kept


def current(
    session: Session, lead_id: int, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> list[LeadSignal]:
    """The lead's latest signal of each type, newest first."""
    latest = (
        for_workspace(select(func.max(LeadSignal.id)), LeadSignal, workspace_id)
        .where(LeadSignal.lead_id == lead_id)
        .group_by(LeadSignal.type)
        .scalar_subquery()
    )
    return list(
        session.scalars(
            for_workspace(select(LeadSignal), LeadSignal, workspace_id)
            .where(LeadSignal.id.in_(latest))
            .order_by(LeadSignal.id.desc())
        )
    )


def record(
    session: Session,
    lead_id: int,
    up_to_message_id: int,
    signals: list[Signal],
    draft_id: int | None,
    now: datetime,
    listed: Sequence[SignalDef] = BUILTIN_SIGNALS,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> list[LeadSignal]:
    """Store the verified signals that are new or changed for this lead; return them."""
    if not signals:
        return []
    known = {s.type: s for s in current(session, lead_id, workspace_id)}
    stored = []
    kept = verified(session, lead_id, up_to_message_id, signals, listed, workspace_id)
    for signal, message_id in kept:
        before = known.get(signal.type)
        if before is not None and (before.strength, before.kind) == (signal.strength, signal.kind):
            continue
        row = LeadSignal(
            workspace_id=workspace_id,
            lead_id=lead_id,
            type=signal.type,
            strength=signal.strength,
            kind=signal.kind,
            quote=signal.quote.strip(),
            message_id=message_id,
            draft_id=draft_id,
            created_at=now,
        )
        session.add(row)
        stored.append(row)
    return stored
