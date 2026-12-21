"""How it's going: volume and reply times for today and the last 7 days, for the Overview page.

Worked out from `leads`, `messages` and `drafts` as they are; nothing new is stored. Days follow
the business's time zone: "today" starts at midnight there, "the last 7 days" at midnight six days
before. A handful of queries, whatever the volume.

Time to first reply: a lead's turn starts with their first message after our last reply and ends
with our next message, however it went out. Each reply counts in the period it was sent in, so a
lead who wrote at 23:50 and got a reply at 00:10 counts today, with a 20-minute wait.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, exists, func, select
from sqlalchemy.orm import Session, aliased

from wingman_leads.core.messaging import REPLY_WINDOW
from wingman_leads.db.models import Draft, Lead, Message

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


def overview_numbers(session: Session, *, now: datetime, zone: ZoneInfo) -> dict[str, Numbers]:
    """The numbers for "today" and "week" (the last 7 days, today included)."""
    starts = period_starts(now, zone)
    today, week = starts["today"], starts["week"]
    numbers = {p: Numbers() for p in PERIODS}

    def per_period(column, condition=True):
        """`today` and `week` sums of rows matching `condition` by `column`'s time."""
        return (
            func.coalesce(func.sum(case((and_(condition, column >= today), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(condition, column >= week), 1), else_=0)), 0),
        )

    # New leads.
    t, w = session.execute(select(*per_period(Lead.created_at))).one()
    numbers["today"].new_leads, numbers["week"].new_leads = t, w

    # Messages in and out.
    t_in, w_in = per_period(Message.created_at, Message.direction == "in")
    t_out, w_out = per_period(Message.created_at, Message.direction == "out")
    row = session.execute(select(t_in, w_in, t_out, w_out).where(Message.created_at >= week)).one()
    numbers["today"].messages_in, numbers["week"].messages_in = row[0], row[1]
    numbers["today"].messages_out, numbers["week"].messages_out = row[2], row[3]

    # Replies by how they went out.
    rows = session.execute(
        select(Draft.status, *per_period(Message.created_at))
        .select_from(Message)
        .outerjoin(Draft, Draft.id == Message.draft_id)
        .where(Message.direction == "out", Message.created_at >= week)
        .where((Message.draft_id.is_not(None)) | (Message.sender == "owner"))
        .group_by(Draft.status)
    ).all()
    for status, t, w in rows:
        how = "by_owner" if status is None else HOW.get(status)
        if how is not None:
            numbers["today"].replies[how] += t
            numbers["week"].replies[how] += w

    # Time to first reply. A turn can't wait longer than the 24-hour window for a free-text
    # reply, so messages from a day before the week are enough to see where each turn began.
    waits = _first_reply_waits(session, since=week - REPLY_WINDOW)
    for period in PERIODS:
        in_period = [wait for sent_at, wait in waits if sent_at >= starts[period]]
        numbers[period].median_first_reply = median(in_period) if in_period else None

    # Leads whose window closed in the period with no reply after their last message. The window
    # closes 24 h after it, so compare the message's time with the period moved back a day.
    replied = aliased(Message)
    answered = exists().where(
        replied.lead_id == Lead.id,
        replied.direction == "out",
        replied.created_at > Lead.last_inbound_at,
    )
    closed_today, closed_week = (
        func.coalesce(func.sum(case((Lead.last_inbound_at >= start - REPLY_WINDOW, 1), else_=0)), 0)
        for start in (today, week)
    )
    t, w = session.execute(
        select(closed_today, closed_week).where(
            Lead.last_inbound_at.is_not(None),
            Lead.last_inbound_at >= week - REPLY_WINDOW,
            Lead.last_inbound_at <= now - REPLY_WINDOW,
            ~answered,
        )
    ).one()
    numbers["today"].windows_missed, numbers["week"].windows_missed = t, w
    return numbers


def _first_reply_waits(session: Session, *, since: datetime) -> list[tuple[datetime, timedelta]]:
    """(when we replied, how long the lead had waited) for every reply since `since`."""
    rows = session.execute(
        select(Message.lead_id, Message.direction, Message.created_at)
        .where(Message.created_at >= since)
        .order_by(Message.lead_id, Message.created_at, Message.id)
    )
    waits: list[tuple[datetime, timedelta]] = []
    lead_id, turn_start = None, None
    for lead, direction, at in rows:
        if lead != lead_id:
            lead_id, turn_start = lead, None
        if direction == "in":
            turn_start = turn_start or at
        elif turn_start is not None:
            waits.append((at, at - turn_start))
            turn_start = None
    return waits
