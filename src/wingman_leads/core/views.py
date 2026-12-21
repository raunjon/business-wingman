"""Read-only views the dashboard is built on: the approval queue, every lead's chat and one lead's
conversation."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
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


@dataclass(frozen=True)
class ChatSummary:
    """One lead's chat as the Leads page lists it."""

    lead: Lead
    # The newest message either way, or None for a lead with no messages yet.
    last_message: Message | None
    message_count: int
    # A draft waits for the owner.
    waiting: bool
    # The lead wrote after the last reply or "handled", and no draft waits yet.
    unanswered: bool


def all_chats(session: Session) -> list[ChatSummary]:
    """Every lead's chat, the most recent activity first (a lead without messages by when it was
    created)."""
    counts = (
        select(
            Message.lead_id,
            func.count().label("n"),
            # Resolution goes by id (see `Lead.resolved_up_to_message_id`), so this does too.
            func.max(Message.id).filter(Message.direction == "in").label("last_in_id"),
        )
        .group_by(Message.lead_id)
        .subquery()
    )
    # The newest message by its own time: a late-delivered older message gets a higher id.
    ranked = select(
        Message.id,
        Message.lead_id,
        func.row_number()
        .over(
            partition_by=Message.lead_id,
            order_by=(Message.created_at.desc(), Message.id.desc()),
        )
        .label("rank"),
    ).subquery()
    newest = select(ranked.c.id, ranked.c.lead_id).where(ranked.c.rank == 1).subquery()
    rows = session.execute(
        select(Lead, Message, counts.c.n, counts.c.last_in_id)
        .outerjoin(counts, counts.c.lead_id == Lead.id)
        .outerjoin(newest, newest.c.lead_id == Lead.id)
        .outerjoin(Message, Message.id == newest.c.id)
    ).all()
    waiting = set(session.scalars(select(Draft.lead_id).where(Draft.status == "pending")))
    chats = [
        ChatSummary(
            lead=lead,
            last_message=last,
            message_count=n or 0,
            waiting=lead.id in waiting,
            unanswered=(
                lead.id not in waiting
                and last_in_id is not None
                and last_in_id > (lead.resolved_up_to_message_id or 0)
            ),
        )
        for lead, last, n, last_in_id in rows
    ]
    chats.sort(
        key=lambda c: (
            c.last_message.created_at if c.last_message else c.lead.created_at,
            c.lead.id,
        ),
        reverse=True,
    )
    return chats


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
