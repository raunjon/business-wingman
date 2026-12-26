"""Drafting a lead's unanswered messages again when what the draft was written from changed.

A draft waiting for the owner was written from what was known then. When the lead moves to
another offering (BW-74), or a payment, a cancellation or a call outcome arrives for it (BW-93),
that draft may now say the wrong thing: it is superseded and the lead is made due, so the next
worker pass drafts its unanswered messages again with what is known now. A draft being written
at that moment is superseded when it is published (`worker._publish`).
"""

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wingman_leads.db.models import Draft, Lead, Message

# The lead events that change what a reply should say (BW-93). Outcomes always do.
EVENTS = frozenset({"payment_received", "cancelled"})


def waiting(session: Session, lead: Lead, now: datetime) -> None:
    """Supersede the lead's waiting drafts and make it due if it has unanswered messages. The
    caller holds the lead (locked) and commits, in the same commit as the change."""
    for draft in session.scalars(
        select(Draft).where(Draft.lead_id == lead.id, Draft.status == "pending")
    ):
        draft.status = "superseded"
        draft.decided_at = now
    unanswered = session.scalar(
        select(Message.id)
        .where(
            Message.lead_id == lead.id,
            Message.direction == "in",
            Message.id > func.coalesce(lead.resolved_up_to_message_id, 0),
        )
        .limit(1)
    )
    if unanswered is not None and (lead.draft_due_at is None or lead.draft_due_at > now):
        lead.draft_due_at = now
    session.flush()
