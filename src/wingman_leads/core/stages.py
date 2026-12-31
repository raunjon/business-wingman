"""Where each lead is on the conversion path (BW-78, spec §6.4).

A lead enters a stage of `path.yaml` when the stage's `when` is met: one of its signals, or an
event. The events are `first_message` (the lead's first message), `template_sent` (the template
of the stage just before went out, sent by Wingman or reported by the business's system),
`outcome_positive` (the human step just before went well) and the events stored on the lead
(`LeadEvent`: `payment_received`, `cancelled` and the business's own, from the API or the
Desk's Mark paid / Cancelled).

Leads only move forward along the path, and may skip stages: a lead at Welcome who pays goes
straight to Ticket. The stage is worked out by replaying everything that happened to the lead in
time order (events by `occurred_at`), so an event that arrives late still lands in its place,
and a repeated one moves nothing. The result never takes a lead back: a lead stays at its stage
until something moves it further on.

Anything that can move a lead (a new message, signal or lead event) marks it `stage_due`, in
the same flush (`watch`); the worker then works it out (`update_due`). A change to `path.yaml`
moves nobody by itself: a lead keeps its stage, shown as removed when the path no longer has it,
until something new happens to it.

Each move is a `LeadStage` row (which becomes the `lead.stage_changed` event) and is kept on the
lead (`stage`, `stage_entered_at`, `stage_reason`).
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import event as sa_event
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.db.models import Lead, LeadEvent, LeadSignal, LeadStage, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.models import ConversionPath, Knowledge, Stage

SWEEP_BATCH = 200
# The events the Desk can record for a business with no system of its own.
DESK_EVENTS = {"payment_received": "Paid", "cancelled": "Cancelled"}
# External ids of the events recorded with the Desk's Mark paid / Cancelled.
DESK_PREFIX = "desk:"
# The outcome_positive event a Converted outcome stores (BW-80), "outcome:<uuid>": random, like the
# Desk's, so it can't take an id your own system already sent to POST /api/leads/events.
OUTCOME_PREFIX = "outcome:"


@dataclass(frozen=True)
class Trigger:
    """Something that happened to a lead that a stage can start on."""

    at: datetime
    # first_message, signal, template_sent, or a lead event's name.
    kind: str
    # The signal type or the template's name.
    detail: str | None
    # Ties at the same time keep the order things were stored in.
    order: tuple[int, int]
    reason: str


@dataclass(frozen=True)
class Step:
    stage: Stage
    at: datetime
    reason: str


def watch(factory: sessionmaker) -> None:
    """Mark a lead `stage_due` whenever a message, signal or event is stored for it."""
    sa_event.listen(factory, "after_flush", _mark_due)


def _mark_due(session: Session, _context) -> None:
    due: dict[int, set[int]] = defaultdict(set)
    for obj in session.new:
        if isinstance(obj, Message | LeadSignal | LeadEvent) and obj.lead_id is not None:
            due[obj.workspace_id].add(obj.lead_id)
    for workspace_id, lead_ids in due.items():
        session.connection().execute(
            for_workspace(update(Lead.__table__), Lead, workspace_id)
            .where(Lead.__table__.c.id.in_(sorted(lead_ids)))
            .values(stage_due=True)
        )


def update_due(
    session: Session, k: Knowledge, now: datetime, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> int:
    """Work out the stage of every lead of the workspace marked due, up to `SWEEP_BATCH`. A
    lead another pass holds is skipped and left for the next. Returns how many were looked at."""
    leads = session.scalars(
        for_workspace(select(Lead), Lead, workspace_id)
        .where(Lead.stage_due.is_(True))
        .order_by(Lead.id)
        .limit(SWEEP_BATCH)
        .with_for_update(skip_locked=True)
    ).all()
    for lead in leads:
        advance(session, lead, k, now)
    return len(leads)


def advance(session: Session, lead: Lead, k: Knowledge, now: datetime) -> list[LeadStage]:
    """Move `lead` as far along the path as what happened to it says; return the moves."""
    # Cleared with an UPDATE: the flag was set by one the loaded lead may not have seen.
    session.execute(
        for_workspace(update(Lead), Lead, lead.workspace_id)
        .where(Lead.id == lead.id)
        .values(stage_due=False)
    )
    path = k.path
    if path is None:
        return []
    steps = _new_steps(session, lead, path)
    moves = []
    for step in steps:
        row = LeadStage(
            workspace_id=lead.workspace_id,
            lead_id=lead.id,
            stage=step.stage.id,
            previous_stage=lead.stage,
            reason=step.reason,
            entered_at=step.at,
            created_at=now,
        )
        session.add(row)
        lead.stage, lead.stage_entered_at, lead.stage_reason = step.stage.id, step.at, step.reason
        moves.append(row)
    if moves:
        session.flush()
        # The stage the lead ends up at proposes its template (BW-81). Imported here: it reads
        # the lead's facts, which read this module.
        from wingman_leads.core import template_sends

        template_sends.propose(session, lead, moves[-1].stage, k, now)
    # The confirmation template converts the lead (BW-82): looked for with every message.
    from wingman_leads.core import conversions

    conversions.detect(session, lead, k, now)
    return moves


def due_step(session: Session, lead: Lead, k: Knowledge) -> Step | None:
    """The stage a lead marked due will move to when the worker next moves it, worked out
    without moving it; None if it stays where it is. For the drafter (BW-93), which drafts
    before the pass moves leads on and must not be told a new payment beside the old stage."""
    if not lead.stage_due or k.path is None:
        return None
    steps = _new_steps(session, lead, k.path)
    return steps[-1] if steps else None


def _new_steps(session: Session, lead: Lead, path: ConversionPath) -> list[Step]:
    """The stages the lead enters from where it is now, oldest first."""
    steps = replay(path, triggers(session, lead.id, lead.workspace_id))
    current = index(path, lead.stage)
    if lead.stage is not None and current is None:
        # The path no longer has the lead's stage: only what happened since can move it.
        steps = [s for s in steps if lead.stage_entered_at and s.at > lead.stage_entered_at]
        return steps[-1:]
    if current is not None:
        return [s for s in steps if index(path, s.stage.id) > current]
    return steps


def replay(path: ConversionPath, happened: Iterable[Trigger]) -> list[Step]:
    """The stages a lead enters, in order, given what happened to it, oldest first."""
    steps: list[Step] = []
    at = -1
    for trigger in sorted(happened, key=lambda t: (t.at, t.order)):
        for i in range(at + 1, len(path.stages)):
            if _starts(path, i, trigger):
                steps.append(Step(path.stages[i], trigger.at, trigger.reason))
                at = i
                break
    return steps


def _starts(path: ConversionPath, i: int, trigger: Trigger) -> bool:
    when = path.stages[i].when
    if when.signals:
        return trigger.kind == "signal" and trigger.detail in when.signals
    if when.event == "template_sent":
        before = path.stages[i - 1] if i > 0 else None
        return (
            trigger.kind == "template_sent"
            and before is not None
            and before.template is not None
            and trigger.detail == before.template
        )
    return trigger.kind == when.event


def index(path: ConversionPath, stage_id: str | None) -> int | None:
    return next((i for i, s in enumerate(path.stages) if s.id == stage_id), None)


def triggers(
    session: Session, lead_id: int, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> list[Trigger]:
    """Everything that happened to the lead that a stage can start on."""
    found: list[Trigger] = []
    first = session.scalars(
        for_workspace(select(Message), Message, workspace_id)
        .where(Message.lead_id == lead_id, Message.direction == "in")
        .order_by(Message.created_at, Message.id)
        .limit(1)
    ).first()
    if first is not None:
        found.append(
            Trigger(first.created_at, "first_message", None, (0, first.id), "First message")
        )
    for m in session.scalars(
        for_workspace(select(Message), Message, workspace_id).where(
            Message.lead_id == lead_id, Message.direction == "out", Message.template.is_not(None)
        )
    ):
        found.append(
            Trigger(
                m.created_at, "template_sent", m.template, (0, m.id), f"Sent template {m.template}"
            )
        )
    for s in session.scalars(
        for_workspace(select(LeadSignal), LeadSignal, workspace_id).where(
            LeadSignal.lead_id == lead_id
        )
    ):
        found.append(
            Trigger(s.created_at, "signal", s.type, (1, s.id), f"Signal {s.type}: “{s.quote}”")
        )
    for e in session.scalars(
        for_workspace(select(LeadEvent), LeadEvent, workspace_id).where(
            LeadEvent.lead_id == lead_id
        )
    ):
        found.append(Trigger(e.occurred_at, e.event, None, (2, e.id), _event_reason(e)))
    return found


def _event_reason(e: LeadEvent) -> str:
    if e.external_id.startswith(DESK_PREFIX):
        by = "the Desk"
    elif e.external_id.startswith(OUTCOME_PREFIX):
        by = "a call outcome"
    else:
        by = "your system"
    return f"Event {e.event}, from {by}"


def stage_view(path: ConversionPath | None, lead: Lead) -> dict | None:
    """The lead's stage for a page: id, name, kind, whether the path still has it, when and why."""
    if lead.stage is None:
        return None
    stage = next((s for s in path.stages if s.id == lead.stage), None) if path else None
    return {
        "id": lead.stage,
        "name": stage.name if stage else lead.stage,
        "kind": stage.kind if stage else None,
        "removed": stage is None,
        "entered_at": lead.stage_entered_at,
        "reason": lead.stage_reason,
    }


def human(path: ConversionPath | None) -> list[str]:
    """The path's stages a person does (a call), in order."""
    return [s.id for s in path.stages if s.kind == "human"] if path else []


def stage_filter(
    path: ConversionPath | None, stage: str | None, to_call: bool
) -> frozenset[str] | None:
    """The stages a listed lead may be at: `stage`, the human ones when `to_call`, or both;
    None for any."""
    wanted = frozenset({stage}) if stage else None
    if to_call:
        people = frozenset(human(path))
        wanted = people if wanted is None else wanted & people
    return wanted
