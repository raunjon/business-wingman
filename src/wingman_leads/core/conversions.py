"""Conversions (BW-82, spec G9): a lead converts when path.yaml's confirmation template is sent
to it, or when someone marks it converted for a confirmation sent some other way.

- `detect` runs with the stage engine (`stages.advance`), which looks at every lead a new
  message marks due. Each of the lead's messages is looked at once
  (`Lead.conversion_checked_up_to`), so a confirmation counts for the offering the lead is on
  when it is sent: one sent for an earlier offering doesn't count again after the lead moves to
  another. A change of the lead's offering (core/lead_offerings.py) runs `detect` first, so a
  confirmation sent just before it counts for the old offering. Wingman's own sends are
  `sent` (they have a `TemplateSend`); one the business's system reported is `reported`.
- `mark` is the Desk's Mark converted and `POST /api/leads/conversions`.

Once per lead and offering (a unique constraint): a second confirmation, or a mark after one,
changes nothing. Each conversion becomes the `lead.converted` event (core/events.py).
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from wingman_leads.core import lead_offerings
from wingman_leads.db.models import ConversionHow, Lead, LeadConversion, Message, TemplateSend
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.models import Knowledge

LABELS: dict[str, str] = {
    "sent": "confirmation sent by Wingman",
    "reported": "confirmation sent by your system",
    "desk": "marked converted",
    "api": "marked converted by your system",
}


def detect(session: Session, lead: Lead, k: Knowledge, now: datetime) -> list[LeadConversion]:
    """Convert the lead for each confirmation sent to it since its messages were last looked at.
    The caller holds the lead and commits."""
    if k.path is None:
        return []
    after = lead.conversion_checked_up_to or 0
    newest = session.scalar(
        for_workspace(select(func.max(Message.id)), Message, lead.workspace_id).where(
            Message.lead_id == lead.id
        )
    )
    if newest is None or newest <= after:
        return []
    confirmations = session.scalars(
        for_workspace(select(Message), Message, lead.workspace_id)
        .where(
            Message.lead_id == lead.id,
            Message.id > after,
            Message.id <= newest,
            Message.direction == "out",
            Message.template == k.path.confirmation_template,
        )
        .order_by(Message.id)
    ).all()
    lead.conversion_checked_up_to = newest
    made = []
    for message in confirmations:
        ours = session.scalar(
            for_workspace(select(TemplateSend.id), TemplateSend, lead.workspace_id)
            .where(TemplateSend.message_id == message.id)
            .limit(1)
        )
        how = "sent" if ours else "reported"
        row = _convert(session, lead, k, how, message.created_at, message.id, now)
        if row is not None:
            made.append(row)
    session.flush()
    return made


def mark(
    session: Session, lead: Lead, k: Knowledge, how: ConversionHow, now: datetime
) -> tuple[LeadConversion, bool]:
    """Mark the lead converted for its offering; return the conversion and whether it was there
    already. The caller holds the lead and commits."""
    existing = current(session, lead, k)
    if existing is not None:
        return existing, True
    row = _convert(session, lead, k, how, now, None, now)
    if row is None:  # converted meanwhile (another tab, or the worker)
        return current(session, lead, k), True
    return row, False


def current(session: Session, lead: Lead, k: Knowledge) -> LeadConversion | None:
    """The lead's conversion for the offering it is on now, if any."""
    return session.scalar(
        for_workspace(select(LeadConversion), LeadConversion, lead.workspace_id).where(
            LeadConversion.lead_id == lead.id,
            LeadConversion.offering_id == _offering_id(session, lead, k),
        )
    )


def due(session: Session, lead: Lead, k: Knowledge) -> datetime | None:
    """When a confirmation sent since `detect` last looked would convert the lead, worked out
    without converting it; None if there is none. For the drafter (BW-93), which drafts before
    the pass looks."""
    if k.path is None:
        return None
    return session.scalar(
        for_workspace(select(Message.created_at), Message, lead.workspace_id)
        .where(
            Message.lead_id == lead.id,
            Message.id > (lead.conversion_checked_up_to or 0),
            Message.direction == "out",
            Message.template == k.path.confirmation_template,
        )
        .order_by(Message.id)
        .limit(1)
    )


def label(row: LeadConversion) -> str:
    return LABELS.get(row.how, row.how)


def _convert(
    session: Session,
    lead: Lead,
    k: Knowledge,
    how: ConversionHow,
    at: datetime,
    message_id: int | None,
    now: datetime,
) -> LeadConversion | None:
    """Store the conversion unless the lead already converted for this offering (checked, and
    held by the unique constraint against one stored meanwhile). None when it had."""
    offering_id = _offering_id(session, lead, k)
    exists = session.scalar(
        for_workspace(select(LeadConversion.id), LeadConversion, lead.workspace_id).where(
            LeadConversion.lead_id == lead.id, LeadConversion.offering_id == offering_id
        )
    )
    if exists is not None:
        return None
    row = LeadConversion(
        workspace_id=lead.workspace_id,
        lead_id=lead.id,
        offering_id=offering_id,
        how=how,
        message_id=message_id,
        converted_at=at,
        created_at=now,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        return None
    return row


def _offering_id(session: Session, lead: Lead, k: Knowledge) -> str:
    link = lead_offerings.current(session, lead.id, k, lead.workspace_id)
    return link.offering_id if link else ""


SMALL_SAMPLE = 20


@dataclass
class Funnel:
    """Conversations → converted for one offering (or all of them)."""

    label: str
    conversations: int
    converted: int
    # The offering's id; "" for leads with no offering, None for all leads.
    offering_id: str | None = None

    @property
    def small(self) -> bool:
        return self.conversations < SMALL_SAMPLE


def funnels(
    session: Session,
    k: Knowledge,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> tuple[list[Funnel], Funnel]:
    """For the Overview: per offering, the leads it was about (on it now, or converted for it)
    and how many of them converted for it, in the knowledge's order; then all leads together.
    Leads with no offering count in a row of their own. Every lead ever, in a few queries.

    `since`/`until` (the API's date filter) keep only leads first seen in `[since, until)`, with
    their conversions whenever they happened, so a row never converts more leads than it has."""
    query = for_workspace(select(Lead.id), Lead, workspace_id)
    if since is not None:
        query = query.where(Lead.created_at >= since)
    if until is not None:
        query = query.where(Lead.created_at < until)
    lead_ids = session.scalars(query).all()
    kept = set(lead_ids)
    links = lead_offerings.current_many(session, lead_ids, k, workspace_id)
    about: dict[str, set[int]] = defaultdict(set)
    for lead_id, link in links.items():
        about[link.offering_id if link else ""].add(lead_id)
    won: dict[str, set[int]] = defaultdict(set)
    for lead_id, offering_id in session.execute(
        for_workspace(
            select(LeadConversion.lead_id, LeadConversion.offering_id),
            LeadConversion,
            workspace_id,
        )
    ):
        if lead_id not in kept:
            continue
        won[offering_id].add(lead_id)
        about[offering_id].add(lead_id)
    names = {o.id: o.name for o in k.offerings}
    order = [o.id for o in k.offerings] + sorted(set(about) - set(names) - {""}) + [""]
    rows = [
        Funnel(
            names.get(oid) or ("No offering" if oid == "" else oid),
            len(about[oid]),
            len(won[oid]),
            oid,
        )
        for oid in order
        if about.get(oid)
    ]
    converted = len(set().union(*won.values())) if won else 0
    return rows, Funnel("All leads", len(lead_ids), converted)
