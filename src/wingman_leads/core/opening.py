"""The suggested opening line for a call (BW-80): the only model-written part of the brief.

Written only when the owner asks, kept with the newest message it was written for
(`LeadBrief.opening_message_id`), and written again when asked after the conversation moved on.
Never sent to the lead: the owner reads it before calling.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wingman_leads.assistant.claude import PaidBy, check_budget, payer
from wingman_leads.assistant.models import DraftingChoice, supported_model
from wingman_leads.core import spend
from wingman_leads.db.models import LeadBrief, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.models import Knowledge, Offering

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# The conversation the line is written from: the newest messages, oldest first.
HISTORY = 30
MAX_LINE = 400


@dataclass(frozen=True)
class Turn:
    who: str  # "lead" or "business"
    text: str


@dataclass
class Written:
    """What one call to write the line gave: the line (None when it can't be written) and the
    call's usage, for its spend (BW-85)."""

    line: str | None
    model: str = "fake"
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # Whose key the call was made with (BW-125).
    paid_by: PaidBy = "host"


class OpeningWriter(Protocol):
    def write(
        self, k: Knowledge, name: str | None, offering: Offering | None, turns: list[Turn]
    ) -> Written:
        """One or two sentences to open the call with, and what writing them used. Raises
        `BudgetReached` when the host's key may not be used."""


@dataclass(frozen=True)
class Opening:
    line: str | None
    # The conversation has a newer message than the one the line was written for.
    stale: bool
    at: datetime | None


def current(session: Session, lead_id: int, workspace_id: int = DEFAULT_WORKSPACE_ID) -> Opening:
    """The cached line, and whether the conversation moved on since."""
    brief = session.scalar(
        for_workspace(select(LeadBrief), LeadBrief, workspace_id).where(
            LeadBrief.lead_id == lead_id
        )
    )
    if brief is None or brief.opening_line is None:
        return Opening(None, False, None)
    stale = brief.opening_message_id != _newest(session, lead_id, workspace_id)
    return Opening(brief.opening_line, stale, brief.opening_at)


def suggest(
    session: Session,
    lead_id: int,
    name: str | None,
    offering: Offering | None,
    k: Knowledge,
    writer: OpeningWriter,
    now: datetime,
    api_key_id: int | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> Opening:
    """The cached line when it is still for the newest message; otherwise a new one, stored,
    with the call's spend against `api_key_id` (None: Wingman itself).

    Commits what the session holds before asking the model, so no write lock is held during the
    call (SQLite locks the whole database for a write); the caller commits the line. Raises
    `BudgetReached` when a new line is needed and the month's budget is spent."""
    newest = _newest(session, lead_id, workspace_id)
    cached = current(session, lead_id, workspace_id)
    if cached.line is not None and not cached.stale:
        return cached
    turns = _turns(session, lead_id, workspace_id)
    session.commit()
    written = writer.write(k, name, offering, turns)
    spend.record(
        session,
        written,
        kind="opening",
        at=now,
        api_key_id=api_key_id,
        ref_id=lead_id,
        workspace_id=workspace_id,
    )
    line = written.line
    if line:
        brief = brief_row(session, lead_id, workspace_id)
        brief.opening_line = line.strip()[:MAX_LINE]
        brief.opening_message_id = newest
        brief.opening_at = now
    return current(session, lead_id, workspace_id)


def brief_row(
    session: Session, lead_id: int, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> LeadBrief:
    """The lead's brief row, made when first needed."""
    brief = session.scalar(
        for_workspace(select(LeadBrief), LeadBrief, workspace_id).where(
            LeadBrief.lead_id == lead_id
        )
    )
    if brief is None:
        brief = LeadBrief(workspace_id=workspace_id, lead_id=lead_id, notes="")
        session.add(brief)
        session.flush()
    return brief


def _newest(session: Session, lead_id: int, workspace_id: int) -> int | None:
    return session.scalar(
        for_workspace(select(func.max(Message.id)), Message, workspace_id).where(
            Message.lead_id == lead_id
        )
    )


def _turns(session: Session, lead_id: int, workspace_id: int) -> list[Turn]:
    rows = session.scalars(
        for_workspace(select(Message), Message, workspace_id)
        .where(Message.lead_id == lead_id, Message.body.is_not(None))
        .order_by(Message.id.desc())
        .limit(HISTORY)
    ).all()
    return [
        Turn("lead" if m.direction == "in" else "business", m.body or "") for m in reversed(rows)
    ]


SYSTEM = """You help the owner of {business} get ready to phone a lead who wrote to them on \
WhatsApp. Write the first thing the owner could say when the lead picks up: one or two short, \
warm, natural spoken sentences that greet them by name if known, say who is calling, and pick up \
from what the lead last asked or said. Use only what the conversation says. Don't invent facts, \
prices, dates or promises, and don't sell. Answer with the line only, no quotes or labels."""


class ClaudeOpener:
    """Writes the line with the drafting model chosen on the Settings page, at low effort."""

    def __init__(self, client: Any, choose) -> None:
        self._client = client
        self._choose = choose

    def write(
        self, k: Knowledge, name: str | None, offering: Offering | None, turns: list[Turn]
    ) -> Written:
        check_budget(self._client)
        choice: DraftingChoice = self._choose()
        lines = [f"Lead's name: {name or 'unknown'}"]
        if offering is not None:
            lines.append(f"They are asking about: {offering.name}")
        lines += ["", "Conversation, oldest first:"]
        lines += [f"[{t.who}] {t.text}" for t in turns]
        request: dict[str, Any] = {
            "model": choice.model,
            "max_tokens": 2000,
            "system": SYSTEM.format(business=k.settings.name),
            "messages": [{"role": "user", "content": "\n".join(lines)}],
            "output_config": {"effort": "low"},
        }
        model = supported_model(choice.model)
        if model is None or model.server_fallback:
            request["betas"] = [FALLBACK_BETA]
            request["fallbacks"] = "default"
        try:
            response = self._client.beta.messages.create(**request)
        except Exception as error:
            log.warning("opening line failed (%s)", type(error).__name__)
            return Written(None, choice.model)
        usage = getattr(response, "usage", None)
        written = Written(
            None,
            # The model that answered: a fallback may have taken over from the one asked for.
            getattr(response, "model", None) or choice.model,
            getattr(usage, "input_tokens", 0) or 0,
            getattr(usage, "output_tokens", 0) or 0,
            getattr(usage, "cache_read_input_tokens", 0) or 0,
            getattr(usage, "cache_creation_input_tokens", 0) or 0,
            payer(self._client),
        )
        if response.stop_reason == "refusal":
            return written
        text = next((b.text for b in response.content if b.type == "text"), "").strip()
        written.line = text.strip('"“” ') or None
        return written


class FakeOpener:
    """For DRAFTER=fake and tests: a fixed line from the name and offering; keeps each call."""

    def __init__(self) -> None:
        self.calls: list[list[Turn]] = []

    def write(
        self, k: Knowledge, name: str | None, offering: Offering | None, turns: list[Turn]
    ) -> Written:
        self.calls.append(turns)
        about = f" about {offering.name}" if offering else ""
        return Written(f"Hi {name or 'there'}, it's {k.settings.name} calling{about}.")
