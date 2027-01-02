"""How it's going: volume and reply times for today and the last 7 days, for the Overview page.

Worked out from `leads`, `messages` and `drafts` as they are; nothing new is stored. Days follow
the business's time zone: "today" starts at midnight there, "the last 7 days" at midnight six days
before. A handful of queries, whatever the volume.

Time to first reply: a lead's turn starts with their first message after our last reply and ends
with our next message, however it went out. Each reply counts in the period it was sent in, so a
lead who wrote at 23:50 and got a reply at 00:10 counts today, with a 20-minute wait. A reply
that failed to send didn't reach the lead, so it neither ends a turn nor counts as an answer.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from wingman_leads.core.messaging import REPLY_WINDOW
from wingman_leads.db.models import Draft, Lead, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace

PERIODS = ("today", "week")

# How a reply went out, by its draft's status; a reply with no draft was written by the owner.
HOW = {
    "sent": "as_drafted",
    "sent_edited": "edited",
    "auto_sent": "automatic",
}


@dataclass
class Numbers:
    new_leads: int = 0
    messages_in: int = 0
    messages_out: int = 0
    # None when no reply was sent in the period.
    median_first_reply: timedelta | None = None
    replies: dict[str, int] = field(
        default_factory=lambda: {"as_drafted": 0, "edited": 0, "by_owner": 0, "automatic": 0}
    )
    windows_missed: int = 0


def period_starts(now: datetime, zone: ZoneInfo) -> dict[str, datetime]:
    today = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    # Midnight six days earlier, in the zone (a fixed 6 * 24 h would drift across DST).
    week = (today.replace(tzinfo=None) - timedelta(days=6)).replace(tzinfo=zone)
    return {"today": today, "week": week}


def overview_numbers(
    session: Session, *, now: datetime, zone: ZoneInfo, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> dict[str, Numbers]:
    """The numbers for "today" and "week" (the last 7 days, today included)."""
    starts = period_starts(now, zone)
    today, week = starts["today"], starts["week"]
    numbers = {p: Numbers() for p in PERIODS}
    # A reply that reached the lead (or may yet): not one the channel reported as failed.
    went_out = and_(
        Message.direction == "out",
        or_(Message.delivery_status.is_(None), Message.delivery_status != "failed"),
    )

    def per_period(column, condition=True):
        """`today` and `week` sums of rows matching `condition` by `column`'s time."""
        return (
            func.coalesce(func.sum(case((and_(condition, column >= today), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(condition, column >= week), 1), else_=0)), 0),
        )

    # New leads.
    t, w = session.execute(
        for_workspace(select(*per_period(Lead.created_at)), Lead, workspace_id)
    ).one()
    numbers["today"].new_leads, numbers["week"].new_leads = t, w

    # Messages in and out.
    t_in, w_in = per_period(Message.created_at, Message.direction == "in")
    t_out, w_out = per_period(Message.created_at, Message.direction == "out")
    row = session.execute(
        for_workspace(select(t_in, w_in, t_out, w_out), Message, workspace_id).where(
            Message.created_at >= week
        )
    ).one()
    numbers["today"].messages_in, numbers["week"].messages_in = row[0], row[1]
    numbers["today"].messages_out, numbers["week"].messages_out = row[2], row[3]

    # Replies by how they went out.
    rows = session.execute(
        for_workspace(select(Draft.status, *per_period(Message.created_at)), Message, workspace_id)
        .select_from(Message)
        .outerjoin(Draft, Draft.id == Message.draft_id)
        .where(went_out, Message.created_at >= week)
        .where((Message.draft_id.is_not(None)) | (Message.sender == "owner"))
        .group_by(Draft.status)
    ).all()
    for status, t, w in rows:
        how = "by_owner" if status is None else HOW.get(status)
        if how is not None:
            numbers["today"].replies[how] += t
            numbers["week"].replies[how] += w

    # Time to first reply.
    waits = _first_reply_waits(session, since=week, workspace_id=workspace_id)
    for period in PERIODS:
        in_period = [wait for sent_at, wait in waits if sent_at >= starts[period]]
        numbers[period].median_first_reply = median(in_period) if in_period else None

    # Leads whose window closed in the period with no reply after their last message. The window
    # closes 24 elapsed hours after it, so compare the message's time with the period's start
    # moved back 24 h, in UTC (in local time a DST change would make that 23 or 25 h).
    replied = aliased(Message)
    answered = for_workspace(exists(), replied, workspace_id).where(
        replied.lead_id == Lead.id,
        replied.direction == "out",
        or_(replied.delivery_status.is_(None), replied.delivery_status != "failed"),
        replied.created_at > Lead.last_inbound_at,
    )
    today_from, week_from = (start.astimezone(UTC) - REPLY_WINDOW for start in (today, week))
    closed_today, closed_week = (
        func.coalesce(func.sum(case((Lead.last_inbound_at >= start, 1), else_=0)), 0)
        for start in (today_from, week_from)
    )
    t, w = session.execute(
        for_workspace(select(closed_today, closed_week), Lead, workspace_id).where(
            Lead.last_inbound_at.is_not(None),
            Lead.last_inbound_at >= week_from,
            Lead.last_inbound_at <= now - REPLY_WINDOW,
            ~answered,
        )
    ).one()
    numbers["today"].windows_missed, numbers["week"].windows_missed = t, w
    return numbers


def _first_reply_waits(
    session: Session, *, since: datetime, workspace_id: int
) -> list[tuple[datetime, timedelta]]:
    """(when we replied, how long the lead had waited) for every reply sent since `since`.

    A turn can last days (each message from the lead reopens the window), so each lead's messages
    are read from their last reply before `since`, not from a fixed lookback. One query."""
    went_out = and_(
        Message.direction == "out",
        or_(Message.delivery_status.is_(None), Message.delivery_status != "failed"),
    )
    # Leads we replied to since `since`, with their last reply before it (None if there's none).
    earlier = aliased(Message)
    anchors = (
        for_workspace(
            select(
                Message.lead_id.label("lead_id"),
                for_workspace(select(func.max(earlier.created_at)), earlier, workspace_id)
                .where(
                    earlier.lead_id == Message.lead_id,
                    earlier.direction == "out",
                    or_(earlier.delivery_status.is_(None), earlier.delivery_status != "failed"),
                    earlier.created_at < since,
                )
                .scalar_subquery()
                .label("anchor"),
            ),
            Message,
            workspace_id,
        )
        .where(went_out, Message.created_at >= since)
        .group_by(Message.lead_id)
        .subquery()
    )
    rows = session.execute(
        for_workspace(
            select(Message.lead_id, Message.direction, Message.created_at, went_out),
            Message,
            workspace_id,
        )
        .join(anchors, anchors.c.lead_id == Message.lead_id)
        .where(or_(anchors.c.anchor.is_(None), Message.created_at > anchors.c.anchor))
        .order_by(Message.lead_id, Message.created_at, Message.id)
    )
    waits: list[tuple[datetime, timedelta]] = []
    lead_id, turn_start = None, None
    for lead, direction, at, reached in rows:
        if lead != lead_id:
            lead_id, turn_start = lead, None
        if direction == "in":
            turn_start = turn_start or at
        elif reached and turn_start is not None:
            if at >= since:
                waits.append((at, at - turn_start))
            turn_start = None
    return waits
