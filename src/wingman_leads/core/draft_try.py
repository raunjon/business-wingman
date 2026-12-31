"""Try the knowledge draft (BW-114): the reply Wingman would draft from the draft knowledge,
beside the one from the live knowledge, for a lead or a typed message. Nothing is sent or kept.

Both sides run the same drafter, with the same prompt and inputs a real draft gets: the lead's
recent messages, its offering, the facts it still needs and its status. Each is worked out
against that side's knowledge, so an offering only the draft has is seen only on the draft side.
The inputs are read in a session that is rolled back, and no draft, proposal, signal, offering
link or event is written. The only rows written are the Claude calls (BW-85 spend), recorded
against the API key that asked, or Wingman itself; `DRAFTER=fake` costs nothing.
"""

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.assistant.claude import BUDGET_REACHED, BUDGET_REASON
from wingman_leads.assistant.drafter import Drafter
from wingman_leads.assistant.schema import DraftOutcome, HistoryItem, LeadStatus
from wingman_leads.checks.run import run_checks
from wingman_leads.core import lead_facts, lead_offerings, lead_status, spend
from wingman_leads.db.models import Lead, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace
from wingman_leads.knowledge.models import Knowledge

# As many messages as a real draft reads (core.worker.HISTORY_MESSAGES).
HISTORY_MESSAGES = 20
MAX_MESSAGE = 4000

NO_DRAFT = "There is no draft to try: save an edit first."
NO_INPUT = "Pick a lead or type a message to try the draft on."
NOT_A_LEAD = "There is no lead with this id."
EMPTY_LEAD = "This lead has no messages to draft a reply to."


class TryRefused(Exception):
    def __init__(self, code: str, message: str, problems: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.problems = problems or []


@dataclass(frozen=True)
class Side:
    """One side's reply: what the drafter wrote, or why there is none."""

    version: str
    reply: str | None
    citations: list[str]
    needs_person: bool
    reasons: list[str]  # why a person would need to answer (the model's, then failed checks)
    error: str | None
    model: str


@dataclass(frozen=True)
class TryResult:
    live: Side
    draft: Side
    lead_id: int | None
    history: list[HistoryItem] = field(default_factory=list)


@dataclass(frozen=True)
class _Inputs:
    history: list[HistoryItem]
    offering_id: str | None
    missing: list[str] | None
    status: LeadStatus | None


def try_draft(
    holder,
    sessions: sessionmaker[Session],
    drafter: Drafter,
    now: datetime,
    *,
    lead_id: int | None = None,
    message: str | None = None,
    api_key_id: int | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> TryResult:
    """Draft a reply from the live and the draft knowledge. Raises `TryRefused`."""
    store = holder.drafts if holder.repo is not None else None
    if store is None or store.view() is None:
        raise TryRefused("no_draft", NO_DRAFT)
    from wingman_leads.knowledge.models import KnowledgeError

    try:
        draft_k = holder.check_set(store.draft_set())
    except KnowledgeError as exc:
        raise TryRefused(
            "draft_failing",
            "The draft doesn't pass the checks, so it can't be tried.",
            exc.errors,
        ) from None
    live_k = holder.current
    text = (message or "").strip()
    if lead_id is None and not text:
        raise TryRefused("no_input", NO_INPUT)

    with sessions() as session:
        try:
            if lead_id is not None:
                live_in = _lead_inputs(session, lead_id, live_k, workspace_id)
                draft_in = _lead_inputs(session, lead_id, draft_k, workspace_id)
            else:
                one = [HistoryItem(direction="in", text=text[:MAX_MESSAGE], kind="text", at=now)]
                live_in = draft_in = _Inputs(one, None, None, None)
        finally:
            session.rollback()  # read only: nothing the helpers touched is kept

    live_out = _run(drafter, live_k, live_in, now)
    draft_out = _run(drafter, draft_k, draft_in, now)
    with sessions() as session:
        for outcome in (live_out, draft_out):
            spend.record_run(
                session,
                outcome,
                kind="draft_try",
                at=now,
                api_key_id=api_key_id,
                workspace_id=workspace_id,
            )
        session.commit()
    if BUDGET_REACHED in (live_out.error, draft_out.error):
        raise TryRefused(BUDGET_REACHED, f"{BUDGET_REASON}.")
    return TryResult(
        live=_side(live_out, live_k, now),
        draft=_side(draft_out, draft_k, now),
        lead_id=lead_id,
        history=live_in.history,
    )


def _lead_inputs(session: Session, lead_id: int, k: Knowledge, workspace_id: int) -> _Inputs:
    lead = get_in_workspace(session, Lead, lead_id, workspace_id)
    if lead is None:
        raise TryRefused("unknown_lead", NOT_A_LEAD)
    recent = session.scalars(
        for_workspace(select(Message), Message, workspace_id)
        .where(Message.lead_id == lead_id)
        .order_by(Message.id.desc())
        .limit(HISTORY_MESSAGES)
    ).all()
    if not recent:
        raise TryRefused("empty_lead", EMPTY_LEAD)
    history = [
        HistoryItem(direction=m.direction, text=m.body, kind=m.kind, at=m.created_at)
        for m in reversed(recent)
    ]
    link = lead_offerings.current(session, lead_id, k, workspace_id)
    facts = lead_facts.for_lead(session, lead, link.offering if link else None, k)
    status = lead_status.for_lead(session, lead, k)
    return _Inputs(
        history=history,
        offering_id=link.offering_id if link else None,
        missing=lead_facts.labels(facts.missing) if facts and facts.missing else None,
        status=None if status.empty() else status,
    )


def _run(drafter: Drafter, k: Knowledge, inputs: _Inputs, now: datetime) -> DraftOutcome:
    from wingman_leads.core.worker import _draft  # the worker's call, with its guard

    return _draft(
        drafter, k, inputs.history, now, inputs.offering_id, inputs.missing, inputs.status
    )


def _side(outcome: DraftOutcome, k: Knowledge, now: datetime) -> Side:
    result = outcome.result
    if result is None:
        return Side(
            version=k.version,
            reply=None,
            citations=[],
            needs_person=True,
            reasons=[f"No reply was drafted ({outcome.error})."],
            error=outcome.error,
            model=outcome.model,
        )
    failures = run_checks(result, k, now)
    reasons = (
        [result.needs_human_reason] if result.needs_human and result.needs_human_reason else []
    )
    reasons += [f"{f.code}: {f.detail}" if f.detail else f.code for f in failures]
    return Side(
        version=k.version,
        reply=result.reply,
        citations=list(result.citations),
        needs_person=result.needs_human or bool(failures),
        reasons=reasons,
        error=None,
        model=outcome.model,
    )
