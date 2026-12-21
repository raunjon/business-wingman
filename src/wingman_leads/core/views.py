"""Read-only views the dashboard is built on: the approval queue, every lead's chat and one lead's
conversation."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import case, func, select, type_coerce
from sqlalchemy.orm import Session

from wingman_leads.core.messaging import MessagingCore
from wingman_leads.db.base import UTCDateTime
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
    # The draft waiting for the owner (the newest, if somehow there are several).
    pending_draft: Draft | None = None
    # Our newest message to the lead, for whether it was delivered.
    last_reply: Message | None = None
    # When the lead's oldest unanswered message was sent, for an open chat.
    waiting_since: datetime | None = None


def all_chats(session: Session, *, lead_ids: Collection[int] | None = None) -> list[ChatSummary]:
    """Every lead's chat (or only `lead_ids`'), the most recent activity first (a lead without
    messages by when it was created). A fixed number of queries, however many leads."""
    # Resolution goes by id (see `Lead.resolved_up_to_message_id`), so this does too.
    unresolved_in = (Message.direction == "in") & (
        Message.id > func.coalesce(Lead.resolved_up_to_message_id, 0)
    )
    counts = (
        select(
            Message.lead_id,
            func.count().label("n"),
            func.max(Message.id).filter(Message.direction == "in").label("last_in_id"),
            func.max(Message.id).filter(Message.direction == "out").label("last_out_id"),
            # Typed, so SQLite's text comes back as an aware datetime.
            type_coerce(func.min(case((unresolved_in, Message.created_at))), UTCDateTime).label(
                "waiting_since"
            ),
        )
        .join(Lead, Lead.id == Message.lead_id)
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
    query = (
        select(
            Lead,
            Message,
            counts.c.n,
            counts.c.last_in_id,
            counts.c.last_out_id,
            counts.c.waiting_since,
        )
        .outerjoin(counts, counts.c.lead_id == Lead.id)
        .outerjoin(newest, newest.c.lead_id == Lead.id)
        .outerjoin(Message, Message.id == newest.c.id)
    )
    pending_query = select(Draft).where(Draft.status == "pending").order_by(Draft.id)
    if lead_ids is not None:
        query = query.where(Lead.id.in_(lead_ids))
        pending_query = pending_query.where(Draft.lead_id.in_(lead_ids))
    rows = session.execute(query).all()
    # The newest wins: ordered by id, later drafts overwrite earlier ones.
    pending = {d.lead_id: d for d in session.scalars(pending_query)}
    out_ids = [row.last_out_id for row in rows if row.last_out_id is not None]
    replies = (
        {m.lead_id: m for m in session.scalars(select(Message).where(Message.id.in_(out_ids)))}
        if out_ids
        else {}
    )
    chats = []
    for lead, last, n, last_in_id, _, since in rows:
        draft = pending.get(lead.id)
        unanswered = (
            draft is None
            and last_in_id is not None
            and last_in_id > (lead.resolved_up_to_message_id or 0)
        )
        chats.append(
            ChatSummary(
                lead=lead,
                last_message=last,
                message_count=n or 0,
                waiting=draft is not None,
                unanswered=unanswered,
                pending_draft=draft,
                last_reply=replies.get(lead.id),
                waiting_since=since if draft is not None or unanswered else None,
            )
        )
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
