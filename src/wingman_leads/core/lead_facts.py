"""Which facts about its offering a lead has actually received (BW-79).

A lead often misses what the ad said: the date, the price, that it is a paid event. A fact
counts as seen only once a message carrying it was delivered (WhatsApp's delivered or read
status, or the one a business's system reports for a relay lead). A message that is still
`sent`, or `failed`, counts for nothing.

What a delivered message carries is read from the message itself, against the offering as it
is now in the knowledge files:

- the date, time and price: written in the text and the same as the offering's (read the way
  the checks read a draft);
- the payment link: the same link in the text;
- the name and location: written in the text;
- the details: free text that can't be found in a reply, so they count when the message was a
  draft that cited the offering;
- a template: read from its text like any message (the text stored is the template as sent,
  with its variables filled in), so one sent for another offering, or before a price change,
  doesn't count for the offering as it is now.

Nothing is stored: it is worked out when asked, so a price changed in offerings.yaml is no
longer "seen" by leads who were told the old one.
"""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.checks.facts import (
    extract_amounts,
    extract_dates,
    extract_times,
    extract_urls,
)
from wingman_leads.checks.run import url_key
from wingman_leads.core import stages
from wingman_leads.db.models import Lead, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.models import REQUIRED_FACTS, Knowledge, Offering, Stage

DELIVERED = ("delivered", "read")
# Facts in the order a page lists them.
ORDER = list(REQUIRED_FACTS)
# Shown to the owner and the drafter: offering.payment_link → "payment link".
LABELS = {fact: fact.removeprefix("offering.").replace("_", " ") for fact in REQUIRED_FACTS}


@dataclass(frozen=True)
class Facts:
    """Where a lead stands on its offering's facts, for the next stage of the path."""

    offering: Offering
    # Each fact seen, with when the first message carrying it went out.
    seen: dict[str, datetime]
    # The next stage of the path, and the facts it needs that the lead hasn't seen yet (only
    # those the offering has: a free event has no price to tell).
    next_stage: Stage | None
    missing: list[str]
    # The next stage asks for money (its template carries the payment link) and must wait
    # until these are seen: its missing facts, less those its own template carries.
    blocked_on: list[str]


def for_lead(session: Session, lead: Lead, offering: Offering | None, k: Knowledge) -> Facts | None:
    """The lead's facts for `offering`, or None without one."""
    if offering is None:
        return None
    seen = seen_facts(session, lead.id, offering, k, lead.workspace_id)
    stage = next_stage(k, lead.stage)
    missing = [f for f in _needed(stage, offering) if f not in seen]
    blocked_on = []
    if stage is not None and asks_for_money(stage, k):
        carried = sent_facts(k, stage.template)
        blocked_on = [f for f in missing if f not in carried]
    return Facts(offering, seen, stage, missing, blocked_on)


def seen_facts(
    session: Session,
    lead_id: int,
    offering: Offering,
    k: Knowledge,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> dict[str, datetime]:
    """Each fact of `offering` a delivered message to the lead carried, with the first time."""
    messages = session.scalars(
        for_workspace(select(Message), Message, workspace_id)
        .where(
            Message.lead_id == lead_id,
            Message.direction == "out",
            Message.delivery_status.in_(DELIVERED),
        )
        .order_by(Message.created_at, Message.id)
    )
    seen: dict[str, datetime] = {}
    for message in messages:
        for fact in carried(message, offering, k):
            seen.setdefault(fact, message.created_at)
    return {f: seen[f] for f in ORDER if f in seen}


def carried(message: Message, offering: Offering, k: Knowledge) -> set[str]:
    """The facts of `offering` one outbound message carries, delivered or not."""
    found = _in_text(message.body or "", offering, k, message.created_at)
    draft = message.draft
    if draft is not None and f"offering:{offering.id}" in (draft.citations or []):
        found.add("offering.details")
    return {f for f in found if _has(offering, f)}


def next_stage(k: Knowledge, stage_id: str | None) -> Stage | None:
    """The stage after the lead's: the first one before it has any, none after the last or
    when the path no longer has the lead's stage."""
    path = k.path
    if path is None or not path.stages:
        return None
    if stage_id is None:
        return path.stages[0]
    at = stages.index(path, stage_id)
    if at is None or at + 1 >= len(path.stages):
        return None
    return path.stages[at + 1]


def template_facts(k: Knowledge, name: str | None) -> set[str]:
    """The offering facts a template's variables carry, in any of its languages."""
    return {
        v.source
        for t in k.templates
        if t.name == name
        for v in t.variables
        if v.source in REQUIRED_FACTS
    }


def sent_facts(k: Knowledge, name: str | None) -> set[str]:
    """The offering facts the template as it is sent carries: its first approved language (the
    one Wingman sends), not a pending translation or another language. None approved: none."""
    sent = next((t for t in k.templates if t.name == name and t.status == "approved"), None)
    if sent is None:
        return set()
    return {v.source for v in sent.variables if v.source in REQUIRED_FACTS}


def asks_for_money(stage: Stage, k: Knowledge) -> bool:
    """An assistant stage whose template sends the payment link."""
    return stage.kind == "assistant" and "offering.payment_link" in template_facts(
        k, stage.template
    )


def labels(facts: list[str] | dict[str, datetime]) -> list[str]:
    return [LABELS[f] for f in facts]


def _needed(stage: Stage | None, offering: Offering) -> list[str]:
    if stage is None:
        return []
    return [f for f in ORDER if f in stage.required_facts and _has(offering, f)]


def _has(offering: Offering, fact: str) -> bool:
    return getattr(offering, REQUIRED_FACTS[fact]) not in (None, "")


def _in_text(text: str, offering: Offering, k: Knowledge, at: datetime) -> set[str]:
    zone = k.settings.zone
    folded = text.casefold()
    found = set()
    if offering.name and offering.name.casefold() in folded:
        found.add("offering.name")
    if offering.location and offering.location.casefold() in folded:
        found.add("offering.location")
    if offering.price is not None and any(
        a == Decimal(offering.price) for a in extract_amounts(text, k.settings.currency_symbols)
    ):
        found.add("offering.price")
    if offering.starts_at is not None:
        local = offering.starts_at.astimezone(zone)
        # A date as the lead read it when the message went out ("this Saturday", "19 Dec" then
        # meaning the next 19 Dec), year included: unlike the checks' `same_date`, a date with
        # no year written doesn't match the same day in another year after a reschedule.
        day = local.date()
        if any(
            date(d.year, d.month, d.day) == day
            for d in extract_dates(text, at, k.settings.timezone)
        ):
            found.add("offering.date")
        if local.time().replace(tzinfo=None) in extract_times(text):
            found.add("offering.time")
    if offering.payment_link:
        link = url_key(offering.payment_link)
        if any(url_key(u) == link for u in extract_urls(text)):
            found.add("offering.payment_link")
    return found
