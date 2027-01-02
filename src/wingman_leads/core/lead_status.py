"""What has happened to a lead, for the drafter (BW-93): its stage, its latest lead events, the
latest call outcome and its conversion. Read at drafting time from what Wingman already stores
(lead_stages via the lead, lead_events, lead_outcomes, lead_conversions); nothing new is kept.
The worker drafts before its pass moves leads on, so a stage or conversion still due (a payment
or a confirmation since the last pass) is told as it will be, without being stored here.

`mark` is how the worker tells whether a payment, a cancellation or an outcome arrived while a
draft was being written: such a draft is superseded and the lead drafted again (core/redraft.py
does the same for a draft already waiting).
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wingman_leads.assistant.schema import LeadStatus, StatusEvent, StatusOutcome
from wingman_leads.core import conversions, outcomes, redraft, stages
from wingman_leads.db.models import Lead, LeadEvent, LeadOutcome
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.models import Knowledge

# Enough to answer "did my payment go through?"; older events rarely matter to a reply.
EVENTS_SHOWN = 5
# Stored with a Converted outcome only to move the lead on: the outcome itself is shown.
_HIDDEN_EVENTS = ("outcome_positive",)


def for_lead(session: Session, lead: Lead, k: Knowledge) -> LeadStatus:
    """The lead's status now. `LeadStatus.empty()` when nothing has happened to it yet."""
    stage = stages.stage_view(k.path, lead)
    # A payment since the last pass has moved nothing yet: told the stage it will move to.
    step = stages.due_step(session, lead, k)
    if step is not None:
        stage = {"name": step.stage.name, "entered_at": step.at}
    events = session.scalars(
        for_workspace(select(LeadEvent), LeadEvent, lead.workspace_id)
        .where(LeadEvent.lead_id == lead.id, LeadEvent.event.not_in(_HIDDEN_EVENTS))
        .order_by(LeadEvent.occurred_at.desc(), LeadEvent.id.desc())
        .limit(EVENTS_SHOWN)
    ).all()
    outcome = session.scalars(
        for_workspace(select(LeadOutcome), LeadOutcome, lead.workspace_id)
        .where(LeadOutcome.lead_id == lead.id)
        .order_by(LeadOutcome.created_at.desc(), LeadOutcome.id.desc())
        .limit(1)
    ).first()
    conversion = conversions.current(session, lead, k)
    return LeadStatus(
        stage=stage["name"] if stage else None,
        stage_since=stage["entered_at"] if stage else None,
        events=[StatusEvent(name=e.event, at=e.occurred_at) for e in reversed(events)],
        outcome=StatusOutcome(
            outcome=outcomes.LABELS.get(outcome.outcome, outcome.outcome),
            reason=outcome.reason,
            at=outcome.created_at,
        )
        if outcome
        else None,
        converted_at=conversion.converted_at if conversion else conversions.due(session, lead, k),
    )


def mark(
    session: Session, lead_id: int, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> tuple[int, int]:
    """The newest payment or cancellation and the newest outcome stored for the lead, by id:
    a different mark later means one of them arrived since."""
    event = session.scalar(
        for_workspace(select(func.max(LeadEvent.id)), LeadEvent, workspace_id).where(
            LeadEvent.lead_id == lead_id, LeadEvent.event.in_(redraft.EVENTS)
        )
    )
    outcome = session.scalar(
        for_workspace(select(func.max(LeadOutcome.id)), LeadOutcome, workspace_id).where(
            LeadOutcome.lead_id == lead_id
        )
    )
    return event or 0, outcome or 0
