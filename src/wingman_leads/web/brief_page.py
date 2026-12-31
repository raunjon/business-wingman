"""The hand-off brief (BW-80): one page the owner reads before calling a lead, and where they
record how the call went. Made for a phone.

Everything quoted is the lead's own words (their messages and the quotes on their signals, which
the drafter's checks already hold to the lead's messages) or what was sent to them. The only
model-written part is the suggested opening line, written when asked and labelled as a
suggestion (core/opening.py). Needs a logged-in session.
"""

import re
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.assistant.claude import BudgetReached
from wingman_leads.core import lead_facts, lead_offerings, opening, outcomes, signals, stages
from wingman_leads.db.models import Lead, LeadBrief, LeadOutcome, LeadSignal, Message
from wingman_leads.db.scope import for_workspace, get_in_workspace
from wingman_leads.knowledge.models import BUILTIN_SIGNALS, Knowledge
from wingman_leads.web.leads_page import INTEREST
from wingman_leads.web.page_workspace import DASHBOARD, holder_of, workspace_of

router = APIRouter(dependencies=DASHBOARD)

# The lead's own messages the brief quotes, newest last.
THEIR_MESSAGES = 30
SENT = 20
OUTCOMES_SHOWN = 5
MAX_NOTES = 5000
_PHONE = re.compile(r"^\+?[0-9]{8,15}$")


@router.get("/leads/{lead_id}/brief")
def brief(request: Request, lead_id: int, saved: str | None = None) -> Response:
    deps = request.app.state.deps
    k = holder_of(request).current
    now = deps.clock()
    with deps.session_factory() as session:
        lead = _lead(session, lead_id, workspace_of(request))
        context = _context(session, lead, k, now)
    context["saved"] = saved
    return request.app.state.templates.TemplateResponse(request, "brief.html", context)


@router.post("/leads/{lead_id}/brief/notes")
def save_notes(request: Request, lead_id: int, notes: Annotated[str, Form()] = "") -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        _lead(session, lead_id, workspace_of(request))
        row = opening.brief_row(session, lead_id, workspace_of(request))
        row.notes = notes.strip()[:MAX_NOTES]
        row.notes_updated_at = deps.clock()
        session.commit()
    return RedirectResponse(f"/leads/{lead_id}/brief?saved=notes#notes", status_code=303)


@router.post("/leads/{lead_id}/brief/opening")
def suggest_opening(request: Request, lead_id: int) -> Response:
    """Write the opening line, or keep the one written for the conversation as it is."""
    deps = request.app.state.deps
    k = holder_of(request).current
    with deps.session_factory() as session:
        lead = _lead(session, lead_id, workspace_of(request))
        link = lead_offerings.current(session, lead_id, k, lead.workspace_id)
        try:
            opening.suggest(
                session,
                lead_id,
                lead.display_name,
                link.offering if link else None,
                k,
                deps.opener_for(lead.workspace_id),
                deps.clock(),
                workspace_id=lead.workspace_id,
            )
        except BudgetReached as exc:
            raise HTTPException(409, f"{exc}.") from None
        session.commit()
    return RedirectResponse(f"/leads/{lead_id}/brief#opening", status_code=303)


@router.post("/leads/{lead_id}/outcome")
def record_outcome(
    request: Request,
    lead_id: int,
    outcome: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
) -> Response:
    if outcome not in outcomes.LABELS:
        raise HTTPException(422, "Choose how it went")
    deps = request.app.state.deps
    k = holder_of(request).current
    with deps.session_factory() as session:
        lead = get_in_workspace(session, Lead, lead_id, workspace_of(request), with_for_update=True)
        if lead is None:
            raise HTTPException(404, "No such lead")
        outcomes.record(session, lead, outcome, reason, "desk", k, deps.clock())
        session.commit()
    return RedirectResponse(f"/leads/{lead_id}/brief?saved=outcome#outcome", status_code=303)


def _lead(session: Session, lead_id: int, workspace_id: int) -> Lead:
    lead = get_in_workspace(session, Lead, lead_id, workspace_id)
    if lead is None:
        raise HTTPException(404, "No such lead")
    return lead


def _context(session: Session, lead: Lead, k: Knowledge, now: datetime) -> dict:
    link = lead_offerings.current(session, lead.id, k, lead.workspace_id)
    facts = lead_facts.for_lead(session, lead, link.offering if link else None, k)
    stage = stages.stage_view(k.path, lead)
    current = signals.current(session, lead.id, lead.workspace_id)
    notes = session.scalar(
        for_workspace(select(LeadBrief.notes), LeadBrief, lead.workspace_id).where(
            LeadBrief.lead_id == lead.id
        )
    )
    line = opening.current(session, lead.id, lead.workspace_id)
    phone = lead.external_id if _PHONE.match(lead.external_id or "") else None
    return {
        "lead": {
            "id": lead.id,
            "name": lead.display_name or lead.external_id,
            "phone": phone,
            "lost": lead.lost_at is not None,
        },
        "stage": stage,
        "human": stage is not None and stage["kind"] == "human",
        "offering": link.offering.name if link else None,
        "interest": _interest(lead),
        "facts": {
            "seen": lead_facts.labels(facts.seen),
            "missing": lead_facts.labels(facts.missing),
            "next": facts.next_stage.name if facts.next_stage else None,
        }
        if facts
        else None,
        "objections": _objections(session, lead.id, lead.workspace_id),
        "asked": [_signal(s, k) for s in current if s.type != "objection"],
        "told": _sent(session, lead.id, lead.workspace_id),
        "their_words": _their_messages(session, lead.id, lead.workspace_id),
        "opening": line,
        "notes": notes or "",
        "outcomes": _outcomes(session, lead.id, k, lead.workspace_id),
        "choices": outcomes.LABELS,
    }


def _interest(lead: Lead) -> dict | None:
    if not lead.interest:
        return None
    return {
        "level": lead.interest,
        "label": INTEREST.get(lead.interest, lead.interest.capitalize()),
        "reasons": list(lead.interest_reasons or []),
    }


def _objections(session: Session, lead_id: int, workspace_id: int) -> list[dict]:
    """Every objection the lead raised, oldest first, in their own words."""
    rows = session.scalars(
        for_workspace(select(LeadSignal), LeadSignal, workspace_id)
        .where(LeadSignal.lead_id == lead_id, LeadSignal.type == "objection")
        .order_by(LeadSignal.id)
    )
    return [{"kind": r.kind, "quote": r.quote} for r in rows if r.quote]


def _signal(signal: LeadSignal, k: Knowledge) -> dict:
    listed = k.signal(signal.type) or next(
        (s for s in BUILTIN_SIGNALS if s.id == signal.type), None
    )
    return {
        "label": listed.label if listed else signal.type.replace("_", " ").capitalize(),
        "quote": signal.quote,
    }


def _their_messages(session: Session, lead_id: int, workspace_id: int) -> list[str]:
    rows = session.scalars(
        for_workspace(select(Message.body), Message, workspace_id)
        .where(
            Message.lead_id == lead_id,
            Message.direction == "in",
            Message.kind == "text",
            Message.body.is_not(None),
        )
        .order_by(Message.id.desc())
        .limit(THEIR_MESSAGES)
    ).all()
    return list(reversed(rows))


def _sent(session: Session, lead_id: int, workspace_id: int) -> list[dict]:
    rows = session.scalars(
        for_workspace(select(Message), Message, workspace_id)
        .where(Message.lead_id == lead_id, Message.direction == "out", Message.body.is_not(None))
        .order_by(Message.id.desc())
        .limit(SENT)
    ).all()
    return [
        {"text": m.body, "delivered": m.delivery_status in lead_facts.DELIVERED}
        for m in reversed(rows)
    ]


def _outcomes(session: Session, lead_id: int, k: Knowledge, workspace_id: int) -> list[dict]:
    rows = session.scalars(
        for_workspace(select(LeadOutcome), LeadOutcome, workspace_id)
        .where(LeadOutcome.lead_id == lead_id)
        .order_by(LeadOutcome.id.desc())
        .limit(OUTCOMES_SHOWN)
    )
    return [
        {
            "label": outcomes.LABELS[r.outcome],
            "reason": r.reason,
            "source": "your system" if r.source == "api" else None,
            "at": r.created_at.astimezone(k.settings.zone).strftime("%-d %b, %H:%M"),
        }
        for r in rows
    ]
