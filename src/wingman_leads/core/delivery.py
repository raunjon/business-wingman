"""Delivery statuses for outbound messages, as a channel reports them after the send.

A status only moves forward (sent → delivered → read); `failed` always wins and is final. A
reply that failed doesn't count as an answer: the lead goes back in the owner's waiting list.
"""

from datetime import datetime

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from wingman_leads.assistant.prompt import PROMPT_VERSION
from wingman_leads.db.models import Draft, Lead, Message

# The held draft's reason, beside "non-text message" and "drafting failed".
NOT_DELIVERED = "reply not delivered"
_ORDER = {"sent": 1, "delivered": 2, "read": 3}
_MAX_ERROR_CHARS = 500


def record_status(
    session: Session,
    *,
    channel: str,
    external_message_id: str,
    status: str,
    at: datetime,
    error_code: int | None = None,
    error: str | None = None,
) -> Message | None:
    """Apply one status report. Return the message if this report is what made it fail (so the
    caller tells the owner once); otherwise None. Unknown messages and statuses change nothing.

    One conditional UPDATE decides, so two reports for the same message arriving at once can't
    both act on the state they read: the database applies them one after the other, and the
    second sees what the first wrote. Flushes; the caller commits."""
    if status == "failed":
        values = dict(
            delivery_status="failed",
            delivery_status_at=at,
            delivery_error_code=error_code,
            delivery_error=error[:_MAX_ERROR_CHARS] if error else None,
        )
        # Anything not yet failed may fail (a NULL status counts too).
        allowed = or_(Message.delivery_status.is_(None), Message.delivery_status != "failed")
    elif status in _ORDER:
        values = dict(delivery_status=status, delivery_status_at=at)
        earlier = [s for s, rank in _ORDER.items() if rank < _ORDER[status]]
        allowed = or_(Message.delivery_status.is_(None), Message.delivery_status.in_(earlier))
    else:
        return None
    session.flush()
    changed = session.execute(
        update(Message)
        .where(
            Message.channel == channel,
            Message.external_id == external_message_id,
            Message.direction == "out",
            allowed,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if changed.rowcount != 1 or status != "failed":
        if changed.rowcount:
            session.expire_all()
        return None
    return session.scalars(
        select(Message)
        .where(Message.channel == channel, Message.external_id == external_message_id)
        .execution_options(populate_existing=True)
    ).one()


def needs_answer_again(
    session: Session, message: Message, reason: str, *, now: datetime, knowledge_version: str
) -> Draft:
    """Put the lead of a failed reply back in the waiting list, saying why.

    A draft already waiting for the lead carries the warning; otherwise a held draft with no
    reply is created, so the owner writes again rather than re-sending what failed. Flushes.
    """
    lead = message.lead
    # Serialised with the worker publishing a draft for this lead (it takes the same lock), so
    # one of the two always sees the other's draft: see `_held_failures` in the worker.
    session.execute(
        update(Lead)
        .where(Lead.id == lead.id)
        .values(draft_claimed_at=Lead.draft_claimed_at)
        .execution_options(synchronize_session=False)
    )
    warning = f"Your reply didn't reach {lead.display_name or 'the lead'}. {reason}"
    draft = session.scalar(
        select(Draft)
        .where(Draft.lead_id == lead.id, Draft.status == "pending")
        .execution_options(populate_existing=True)
        .order_by(Draft.id.desc())
        .limit(1)
    )
    if draft is None:
        latest_inbound = session.scalar(
            select(func.max(Message.id)).where(
                Message.lead_id == lead.id, Message.direction == "in"
            )
        )
        draft = Draft(
            lead_id=lead.id,
            reply="",
            needs_human=True,
            needs_human_reason=NOT_DELIVERED,
            # "none": no model wrote this; it only holds the lead for the owner.
            model="none",
            prompt_version=PROMPT_VERSION,
            knowledge_version=knowledge_version,
            covers_up_to_message_id=latest_inbound or 0,
            created_at=now,
        )
        session.add(draft)
    draft.send_error = warning
    session.flush()
    return draft
