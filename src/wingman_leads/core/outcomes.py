"""How a step a person does went (BW-80), recorded on the Desk's brief or through the API.

- converted: the step went well. An `outcome_positive` lead event is stored with it, so the
  stage after it (path.yaml's `when: {event: outcome_positive}`) moves the lead on, the same way
  as any other event (core/stages.py).
- not interested: the lead is closed as lost. It leaves the call list.
- maybe, no answer: the lead stays where it is.

Any outcome supersedes a draft waiting for the owner, which was written without it, and drafts
the lead's unanswered messages again (BW-93, core/redraft.py).

A later outcome other than not interested reopens a lost lead.
"""

import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from wingman_leads.core import redraft, stages
from wingman_leads.db.models import Lead, LeadEvent, LeadOutcome, Outcome, OutcomeSource
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID
from wingman_leads.knowledge.models import Knowledge

LABELS: dict[str, str] = {
    "converted": "Converted",
    "maybe": "Maybe",
    "not_interested": "Not interested",
    "no_answer": "No answer",
}
# The lead event a converted outcome stores: `outcome:<outcome id>`.
EVENT_PREFIX = stages.OUTCOME_PREFIX
MAX_REASON = 1000


def record(
    session: Session,
    lead: Lead,
    outcome: Outcome,
    reason: str,
    source: OutcomeSource,
    k: Knowledge,
    now: datetime,
    external_id: str | None = None,
) -> LeadOutcome:
    """Store the outcome and act on it: move a converted lead on, close a not interested one,
    and draft again a reply waiting without it. The caller locks the lead and commits."""
    row = LeadOutcome(
        workspace_id=DEFAULT_WORKSPACE_ID,
        lead_id=lead.id,
        outcome=outcome,
        reason=reason.strip()[:MAX_REASON],
        stage=lead.stage,
        source=source,
        external_id=external_id,
        created_at=now,
    )
    session.add(row)
    session.flush()
    if outcome == "converted":
        session.add(
            LeadEvent(
                workspace_id=DEFAULT_WORKSPACE_ID,
                lead_id=lead.id,
                external_id=f"{EVENT_PREFIX}{uuid.uuid4()}",
                event="outcome_positive",
                occurred_at=now,
                created_at=now,
            )
        )
    lead.lost_at = now if outcome == "not_interested" else None
    session.flush()
    stages.advance(session, lead, k, now)
    redraft.waiting(session, lead, now)
    return row
