"""Drafting a lead's unanswered messages again when what the draft was written from changed.

A draft waiting for the owner was written from what was known then. When the lead moves to
another offering (BW-74), or a payment, a cancellation or a call outcome arrives for it (BW-93),
that draft may now say the wrong thing: it is superseded and the lead is made due, so the next
worker pass drafts its unanswered messages again with what is known now. A draft being written
at that moment is superseded when it is published (`worker._publish`).

A reply that didn't reach the lead (`delivery.needs_answer_again`) is never lost on the way: a
held "reply not delivered" draft stays, and a waiting draft that carried the warning leaves a
held one with it. The next draft replaces the hold and takes the warning over, as it always does.
"""

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wingman_leads.core.delivery import NOT_DELIVERED
from wingman_leads.db.models import Draft, Lead, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace

# The lead events that change what a reply should say (BW-93). Outcomes always do.
EVENTS = frozenset({"payment_received", "cancelled"})


def waiting(session: Session, lead: Lead, now: datetime) -> None:
    """Supersede the lead's waiting drafts and make it due if it has unanswered messages. The
    caller holds the lead (locked) and commits, in the same commit as the change."""
    # Imported here: the worker reads the lead's status, which reads this module.
    from wingman_leads.core.worker import AUTO_SEND_FAILED

    pending = session.scalars(
        for_workspace(select(Draft), Draft, DEFAULT_WORKSPACE_ID).where(
            Draft.lead_id == lead.id, Draft.status == "pending"
        )
    ).all()
    held = any(d.needs_human_reason == NOT_DELIVERED for d in pending)
    for draft in pending:
        if draft.needs_human_reason == NOT_DELIVERED:
            continue  # no reply in it to go stale; it holds the lead until one is sent
        draft.status = "superseded"
        draft.decided_at = now
        warning = draft.send_error
        if warning and not warning.startswith(AUTO_SEND_FAILED) and not held:
            session.add(_hold(draft, warning, now))
            held = True
    unanswered = session.scalar(
        for_workspace(select(Message.id), Message, DEFAULT_WORKSPACE_ID)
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


def _hold(draft: Draft, warning: str, now: datetime) -> Draft:
    """A held "reply not delivered" draft with no reply, carrying the superseded draft's
    warning, as `delivery.needs_answer_again` makes one."""
    return Draft(
        workspace_id=DEFAULT_WORKSPACE_ID,
        lead_id=draft.lead_id,
        reply="",
        needs_human=True,
        needs_human_reason=NOT_DELIVERED,
        model="none",
        prompt_version=draft.prompt_version,
        knowledge_version=draft.knowledge_version,
        covers_up_to_message_id=draft.covers_up_to_message_id,
        send_error=warning,
        created_at=now,
    )
