"""Signals: what the drafter noticed about a lead, kept only with the lead's own words.

A signal's quote must appear in one of the lead's text messages (ignoring case, spacing and
curly quotes), or the signal is dropped, as the fact checks drop invented prices. Each kept
signal names the newest message its quote is in. A signal is stored only when it is new for
the lead or differs from the lead's latest signal of that type (strength or objection), so
the latest row per type is the lead's current view and an unchanged signal is never repeated.
Storing one emits `lead.insight` (core/events.py).
"""

import re
import unicodedata
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wingman_leads.assistant.schema import Signal
from wingman_leads.db.models import LeadSignal, Message

# How far back a quote is looked for: the messages the drafter sees, with room to spare.
QUOTE_LOOKBACK = 100
# A quote this short ("ok", "yes") proves nothing about what the lead meant.
MIN_QUOTE_CHARS = 3

_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'})


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_QUOTES).casefold()
    return re.sub(r"\s+", " ", text).strip()


def verified(
    session: Session, lead_id: int, up_to_message_id: int, signals: list[Signal]
) -> list[tuple[Signal, int]]:
    """The signals whose quote is in the lead's text messages up to `up_to_message_id`, each
    with the newest such message's id. One per type: the first the model gave."""
    messages = session.execute(
        select(Message.id, Message.body)
        .where(
            Message.lead_id == lead_id,
            Message.direction == "in",
            Message.kind == "text",
            Message.id <= up_to_message_id,
        )
        .order_by(Message.id.desc())
        .limit(QUOTE_LOOKBACK)
    ).all()
    return checked(signals, [(m.id, m.body or "") for m in messages])


def checked(signals: list[Signal], messages: list[tuple[int, str]]) -> list[tuple[Signal, int]]:
    """The signals whose quote is in one of `messages` (id, the lead's text; newest first),
    each with the first such message's id. One per type: the first the model gave."""
    bodies = [(mid, normalise(body)) for mid, body in messages]
    kept: list[tuple[Signal, int]] = []
    seen: set[str] = set()
    for signal in signals:
        quote = normalise(signal.quote.strip(" \"'"))
        if signal.type in seen or len(quote) < MIN_QUOTE_CHARS:
            continue
        found = next((mid for mid, body in bodies if quote in body), None)
        if found is None:
            continue
        seen.add(signal.type)
        kept.append((signal, found))
    return kept


def current(session: Session, lead_id: int) -> list[LeadSignal]:
    """The lead's latest signal of each type, newest first."""
    latest = (
        select(func.max(LeadSignal.id))
        .where(LeadSignal.lead_id == lead_id)
        .group_by(LeadSignal.type)
        .scalar_subquery()
    )
    return list(
        session.scalars(
            select(LeadSignal).where(LeadSignal.id.in_(latest)).order_by(LeadSignal.id.desc())
        )
    )


def record(
    session: Session,
    lead_id: int,
    up_to_message_id: int,
    signals: list[Signal],
    draft_id: int | None,
    now: datetime,
) -> list[LeadSignal]:
    """Store the verified signals that are new or changed for this lead; return them."""
    if not signals:
        return []
    known = {s.type: s for s in current(session, lead_id)}
    stored = []
    for signal, message_id in verified(session, lead_id, up_to_message_id, signals):
        objection = signal.objection if signal.type == "objection" else None
        before = known.get(signal.type)
        if before is not None and (before.strength, before.objection) == (
            signal.strength,
            objection,
        ):
            continue
        row = LeadSignal(
            lead_id=lead_id,
            type=signal.type,
            strength=signal.strength,
            objection=objection,
            quote=signal.quote.strip(),
            message_id=message_id,
            draft_id=draft_id,
            created_at=now,
        )
        session.add(row)
        stored.append(row)
    return stored
