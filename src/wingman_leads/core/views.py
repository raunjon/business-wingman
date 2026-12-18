"""Read-only views the dashboard is built on: the approval queue and one lead's conversation."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.core.messaging import MessagingCore
from wingman_leads.db.models import Draft, Lead, Message


@dataclass(frozen=True)
class LeadView:
    lead: Lead
    # The whole conversation, both directions, in the order it happened.
    messages: list[Message]
    # Every draft for the lead, oldest first, whatever became of it.
    drafts: list[Draft]
    pending_draft: Draft | None
    # Whether free text can still be sent (the lead wrote within the last 24 hours).
    window_open: bool


def pending_queue(session: Session) -> list[Draft]:
    """Drafts waiting for the owner, oldest first (ties in creation order)."""
    return list(
        session.scalars(
            select(Draft).where(Draft.status == "pending").order_by(Draft.created_at, Draft.id)
        )
    )


def lead_view(session: Session, lead_id: int, *, now: datetime) -> LeadView:
    """One lead's conversation with its drafts. Raises `LookupError` for an unknown lead."""
    lead = session.get(Lead, lead_id)
    if lead is None:
        raise LookupError(f"no lead with id {lead_id}")
    messages = list(
        session.scalars(select(Message).where(Message.lead_id == lead_id).order_by(Message.id))
    )
    drafts = list(session.scalars(select(Draft).where(Draft.lead_id == lead_id).order_by(Draft.id)))
    # A new message supersedes the pending draft, so there is at most one; the newest wins.
    pending = next((d for d in reversed(drafts) if d.status == "pending"), None)
    return LeadView(
        lead=lead,
        messages=messages,
        drafts=drafts,
        pending_draft=pending,
        window_open=MessagingCore.window_open(lead, now),
    )
