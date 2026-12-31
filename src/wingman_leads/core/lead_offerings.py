"""Which offering each lead is about (BW-74, spec §6.5).

A lead's offering is, in this order: the one the owner chose on the Desk (always wins; the
latest choice), else the one its click-to-WhatsApp ad maps to in `path.yaml` `ads`, else the
one the model inferred (shown as suggested until the owner confirms it), else the offering
marked `current`. Each change is a `LeadOffering` row, so history is kept. A row naming an
offering that is no longer in the knowledge is skipped, so a lead falls back to the next rule.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.core import redraft
from wingman_leads.core.views import OfferingChoice
from wingman_leads.db.models import Lead, LeadOffering
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace
from wingman_leads.knowledge.models import Knowledge, Offering

# Rows that settle a lead's offering: once one exists, the model's guess no longer counts.
_SETTLED = ("owner", "ad")


@dataclass(frozen=True)
class Link:
    lead_id: int
    offering: Offering
    # owner, ad, model, or "current" when nothing links the lead and the current offering is used.
    how: str
    # The model's guess, until the owner confirms it.
    suggested: bool

    @property
    def offering_id(self) -> str:
        return self.offering.id


def current(
    session: Session, lead_id: int, k: Knowledge, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> Link | None:
    """The lead's offering now, or None when nothing links it and no offering is current."""
    return current_many(session, [lead_id], k, workspace_id)[lead_id]


def current_many(
    session: Session,
    lead_ids: Iterable[int],
    k: Knowledge,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> dict[int, Link | None]:
    """`current` for several leads, in one query."""
    ids = list(dict.fromkeys(lead_ids))
    rows: dict[int, list[LeadOffering]] = defaultdict(list)
    if ids:
        found = session.scalars(
            for_workspace(select(LeadOffering), LeadOffering, workspace_id)
            .where(LeadOffering.lead_id.in_(ids))
            .order_by(LeadOffering.id)
        )
        for row in found:
            rows[row.lead_id].append(row)
    return {lead_id: _resolve(lead_id, rows[lead_id], k) for lead_id in ids}


def choice(k: Knowledge, offering_id: str) -> OfferingChoice | None:
    """A filter for the leads about this offering (see `core.views.offering_leads`), or None
    when the knowledge has no such offering."""
    if _offering(k, offering_id) is None:
        return None
    now_on = next((o.id for o in k.offerings if o.status == "current"), None)
    return OfferingChoice(offering_id, frozenset(o.id for o in k.offerings), now_on)


def from_ad(
    session: Session,
    lead_id: int,
    ad_id: str | None,
    k: Knowledge,
    now: datetime,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> None:
    """Link the lead to the offering its click-to-WhatsApp ad maps to. Only the first link
    counts: a lead already linked by an ad or by the owner keeps it; an ad that isn't in
    `path.yaml` `ads` changes nothing."""
    if not ad_id or k.path is None:
        return
    offering_id = next((a.offering for a in k.path.ads if a.ad_id == ad_id), None)
    if (
        offering_id is None
        or _offering(k, offering_id) is None
        or _settled(session, lead_id, k, workspace_id)
    ):
        return
    _before_change(session, lead_id, k, now, workspace_id)
    session.add(
        LeadOffering(
            workspace_id=workspace_id,
            lead_id=lead_id,
            offering_id=offering_id,
            how="ad",
            ad_id=ad_id,
            created_at=now,
        )
    )
    session.flush()


def from_model(
    session: Session,
    lead_id: int,
    offering_id: str | None,
    k: Knowledge,
    now: datetime,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> None:
    """Record the model's guess, unless an ad or the owner settled the lead's offering, the
    offering isn't in the knowledge, or it is the guess already recorded."""
    if offering_id:
        offering_id = offering_id.removeprefix("offering:")
    if (
        not offering_id
        or _offering(k, offering_id) is None
        or _settled(session, lead_id, k, workspace_id)
    ):
        return
    last = session.scalar(
        for_workspace(select(LeadOffering.offering_id), LeadOffering, workspace_id)
        .where(LeadOffering.lead_id == lead_id, LeadOffering.how == "model")
        .order_by(LeadOffering.id.desc())
        .limit(1)
    )
    if last == offering_id:
        return
    _before_change(session, lead_id, k, now, workspace_id)
    session.add(
        LeadOffering(
            workspace_id=workspace_id,
            lead_id=lead_id,
            offering_id=offering_id,
            how="model",
            created_at=now,
        )
    )
    session.flush()


def choose(
    session: Session,
    lead_id: int,
    offering_id: str,
    k: Knowledge,
    now: datetime,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> None:
    """The owner's choice (also how a suggestion is confirmed). Raises ValueError for an
    offering that isn't in the knowledge. Choosing the owner's current choice again changes
    nothing.

    When the lead's offering changes, a draft waiting for the owner was written for the old one:
    it is superseded and the lead's unanswered messages are drafted again. (A draft being
    written right now is superseded when it is published; see `worker._publish`.)"""
    if _offering(k, offering_id) is None:
        raise ValueError(f"unknown offering '{offering_id}'")
    # Locked first, as receiving a message and publishing a draft do, so they take turns.
    lead = session.scalars(
        for_workspace(select(Lead), Lead, workspace_id).where(Lead.id == lead_id).with_for_update()
    ).one()
    before = current(session, lead_id, k, workspace_id)
    last = session.scalar(
        for_workspace(select(LeadOffering.offering_id), LeadOffering, workspace_id)
        .where(LeadOffering.lead_id == lead_id, LeadOffering.how == "owner")
        .order_by(LeadOffering.id.desc())
        .limit(1)
    )
    if last == offering_id:
        return
    _before_change(session, lead_id, k, now, workspace_id)
    session.add(
        LeadOffering(
            workspace_id=workspace_id,
            lead_id=lead_id,
            offering_id=offering_id,
            how="owner",
            created_at=now,
        )
    )
    session.flush()
    if before is not None and before.offering_id == offering_id:
        return
    redraft.waiting(session, lead, now)


def _resolve(lead_id: int, rows: list[LeadOffering], k: Knowledge) -> Link | None:
    known = [(r, o) for r in rows if (o := _offering(k, r.offering_id)) is not None]
    for how in ("owner", "ad", "model"):
        latest = [o for r, o in known if r.how == how]
        if latest:
            return Link(lead_id, latest[-1], how, suggested=how == "model")
    now_on = next((o for o in k.offerings if o.status == "current"), None)
    return Link(lead_id, now_on, "current", suggested=False) if now_on else None


def _settled(session: Session, lead_id: int, k: Knowledge, workspace_id: int) -> bool:
    """Whether the owner or an ad links the lead to an offering still in the knowledge. A link
    to a removed offering is skipped by `_resolve`, so it mustn't block new links either."""
    known = [o.id for o in k.offerings]
    return (
        session.scalar(
            for_workspace(select(LeadOffering.id), LeadOffering, workspace_id)
            .where(
                LeadOffering.lead_id == lead_id,
                LeadOffering.how.in_(_SETTLED),
                LeadOffering.offering_id.in_(known),
            )
            .limit(1)
        )
        is not None
    )


def _offering(k: Knowledge, offering_id: str) -> Offering | None:
    return next((o for o in k.offerings if o.id == offering_id), None)


def _before_change(
    session: Session, lead_id: int, k: Knowledge, now: datetime, workspace_id: int
) -> None:
    """A confirmation already sent counts for the offering the lead was on then (BW-82): judged
    before the lead's offering changes, not at the next worker pass."""
    from wingman_leads.core import conversions  # it reads this module

    lead = get_in_workspace(session, Lead, lead_id, workspace_id)
    if lead is not None:
        conversions.detect(session, lead, k, now)
