"""Interest (BW-76): how interested a lead looks, worked out by fixed rules from what it said.

The model only reports signals, each with the lead's own words (core/signals.py); the rules in
rules.yaml (or the built-in ones) turn the lead's current signals, and when it last wrote, into
warm, cool or cold with reasons. The rules are checked in order: the first that matches decides
the level, and every matching rule of that level gives its reason.

`rescore` stores the result on the lead every time and keeps a `LeadInterest` snapshot only when
the level changes, which emits `lead.interest_changed` (core/events.py). Interest only orders
leads: nothing here stops a lead getting a reply.

Leads are re-scored after each draft (the worker), and by `rescore_due` on every worker pass:
leads never scored, scored under other rules (rules.yaml was edited), or not checked for an
hour (a rule about when the lead last wrote can start or stop matching with time alone). A lead
waiting for a draft is left to the draft, so a new lead's first level is the one its first
message gives it.
"""

from collections.abc import Mapping
from datetime import datetime, timedelta

from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session

from wingman_leads.core import signals
from wingman_leads.db.models import Lead, LeadInterest, LeadSignal
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.models import InterestRule, InterestRules

# How stale a lead's interest may get before a worker pass works it out again.
RECHECK_AFTER = timedelta(hours=1)
# How many leads one worker pass re-scores at most.
SWEEP_BATCH = 500


def evaluate(
    rules: InterestRules,
    current: Mapping[str, LeadSignal],
    last_inbound_at: datetime | None,
    now: datetime,
) -> tuple[str, list[str]]:
    """The level and reasons `rules` give for a lead with `current` signals (by type) whose
    last message was at `last_inbound_at`."""
    matching = [r for r in rules.rules if _matches(r, current, last_inbound_at, now)]
    if not matching:
        return rules.otherwise.level, [rules.otherwise.reason]
    level = matching[0].level
    reasons = [r.reason for r in matching if r.level == level]
    return level, list(dict.fromkeys(reasons))


def _matches(
    rule: InterestRule,
    current: Mapping[str, LeadSignal],
    last_inbound_at: datetime | None,
    now: datetime,
) -> bool:
    when = rule.when
    counted = {
        t for t, s in current.items() if when.strength is None or s.strength == when.strength
    }
    if when.signals and not counted & set(when.signals):
        return False
    if when.all_signals and not set(when.all_signals) <= counted:
        return False
    if set(when.without) & set(current):
        return False
    age = None if last_inbound_at is None else now - last_inbound_at
    if when.wrote_within_days is not None and (
        age is None or age > timedelta(days=when.wrote_within_days)
    ):
        return False
    if when.quiet_for_days is not None and age is not None:
        if age < timedelta(days=when.quiet_for_days):
            return False
    return True


def rescore(
    session: Session, lead: Lead, rules: InterestRules, now: datetime
) -> LeadInterest | None:
    """Work out the lead's interest now and store it on the lead; return the snapshot written
    when the level changed (None when it didn't)."""
    current = {s.type: s for s in signals.current(session, lead.id, lead.workspace_id)}
    level, reasons = evaluate(rules, current, lead.last_inbound_at, now)
    changed = level != lead.interest
    before_level, before_reasons = lead.interest, list(lead.interest_reasons or [])
    if changed or reasons != before_reasons:
        lead.interest_revision = (lead.interest_revision or 0) + 1
    lead.interest = level
    lead.interest_reasons = reasons
    lead.interest_rules_version = rules.version
    lead.interest_checked_at = now
    if not changed:
        return None
    snapshot = LeadInterest(
        workspace_id=lead.workspace_id,
        lead_id=lead.id,
        level=level,
        reasons=reasons,
        rules_version=rules.version,
        previous_level=before_level,
        previous_reasons=before_reasons if before_level is not None else None,
        created_at=now,
    )
    session.add(snapshot)
    return snapshot


def rescore_due(
    session: Session,
    rules: InterestRules,
    now: datetime,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> int:
    """Re-score the workspace's leads whose interest is missing, from other rules, or an hour
    old: at most `SWEEP_BATCH`, the longest unchecked first. Returns how many were re-scored."""
    leads = session.scalars(sweep_query(rules, now, workspace_id)).all()
    for lead in leads:
        rescore(session, lead, rules, now)
    return len(leads)


def sweep_query(
    rules: InterestRules, now: datetime, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> Select[tuple[Lead]]:
    """The leads `rescore_due` takes, locked so that two overlapping worker passes never score
    the same lead (and send its change twice): a lead another pass, or a draft being published,
    holds is skipped and left for the next pass."""
    return (
        for_workspace(select(Lead), Lead, workspace_id)
        .where(
            # A lead waiting for a draft is scored when the draft is written.
            Lead.draft_due_at.is_(None),
            or_(
                Lead.interest_checked_at.is_(None),
                Lead.interest_rules_version.is_(None),
                Lead.interest_rules_version != rules.version,
                Lead.interest_checked_at <= now - RECHECK_AFTER,
            ),
        )
        .order_by(Lead.interest_checked_at.is_not(None), Lead.interest_checked_at, Lead.id)
        .limit(SWEEP_BATCH)
        .with_for_update(skip_locked=True)
    )
