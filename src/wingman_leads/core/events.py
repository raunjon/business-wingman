"""Events for the business's own system, written in the same transaction as the change.

With an events URL set (in `.env`, or by your system over the API: core/integration.py),
sessions from `make_session_factory(..., events=...)` watch what they flush. At commit the net
change becomes events, added to the `events` outbox before the transaction commits, so an event
is never lost and never written for a change that rolled back.
`core.event_sender` posts them later.

What becomes an event:

- a new lead → `lead.created`;
- a new message → `message.received` (from the lead) or `message.sent` (owner, assistant or
  the business's system);
- a new draft that ends the transaction waiting for the owner → `draft.needs_approval`;
- a draft that stops waiting, or one sent automatically → `draft.decided` with its status;
- a new or changed signal about a lead (core/signals.py) → `lead.insight`;
- a change in how interested a lead looks (core/interest.py) → `lead.interest_changed`;
- how a step a person does went (core/outcomes.py) → `lead.outcome_recorded`;
- a lead entering a stage of the path (core/stages.py) → `lead.stage_changed`;
- a lead converting (core/conversions.py) → `lead.converted`;
- a delivery status that moves forward → `message.status_changed` (written by
  `core.delivery.record_status`, which changes messages with a bulk UPDATE the ORM can't see).
- a new version of the knowledge going live, with its files changed (`knowledge.versions`), or
  with offerings sent over the API (`knowledge/sent_offerings.py`, BW-130) → `knowledge.changed`;
- the knowledge synced from its GitHub repo to a new commit (`knowledge.versions`, BW-111) →
  `knowledge.synced`;
- a change to the knowledge draft: saved, restored into, rebased, conflicted or discarded
  (`knowledge/drafts.py`, BW-113) → `knowledge.draft_changed`;
- a pull request Wingman opened on the knowledge repo merged on GitHub and went live
  (`knowledge/drafts.py`, BW-115; Wingman's own changes, BW-116) → `knowledge.published`;
- a setup run that finished (`web/setup_page.py`, `setup_agent/store.py`) →
  `setup.proposal_ready`;
- Meta's decision on a submitted template draft (`setup_agent/submission.py`) →
  `template.status_changed`;
- a change to a mode, the drafting choice or the reply wait (`core/settings_changes.py`), or to a
  workspace's own settings (`core/workspace_settings.py`, BW-120: secrets as hints only) →
  `settings.changed`;
- a workspace reaching its monthly cap on the host's Claude key, once a month
  (`core/claude_accounts.py`, BW-125) → `workspace.budget_reached`.

The last eight are about no lead: `lead` is null.

An event belongs to the workspace of what changed, and is written only when that workspace has
somewhere to send its own (BW-123): the session's `on` is asked about each workspace a commit
touched, so one workspace's change is never written for, or sent to, another. The events about no
lead (a workspace's knowledge and settings) are its own the same way.

A draft written and discarded in the same transaction (the lead wrote again while it was being
drafted) is no event: nobody was ever asked to approve it.

Payloads carry no knowledge-file content (no citations, no check details) and no secrets.
"""

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import event as sa_event
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.db.base import utcnow
from wingman_leads.db.models import (
    Draft,
    Event,
    Lead,
    LeadConversion,
    LeadInterest,
    LeadOutcome,
    LeadSignal,
    LeadStage,
    Message,
)
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace

EVENT_TYPES = (
    "lead.created",
    "message.received",
    "message.sent",
    "message.status_changed",
    "draft.needs_approval",
    "draft.decided",
)

_ENABLED = "events"
_SEEN = "_events_seen"
# Within one commit: leads before their messages, messages before the drafts they decide.
_RANK = {
    Lead: 0,
    Message: 1,
    LeadSignal: 2,
    LeadInterest: 3,
    # An outcome before the stage it moves the lead to.
    LeadOutcome: 4,
    LeadStage: 5,
    # A conversion after the stage the confirmation moved the lead to.
    LeadConversion: 6,
    Draft: 7,
}


def watch(factory: sessionmaker, on: Callable[[int, Session], bool] | None = None) -> None:
    """Make every session from `factory` write events: always, or with `on(workspace_id,
    session)`, for each workspace whenever it says so at commit time (the workspace has somewhere
    to send them, `Integration.events_enabled`)."""
    factory.kw.setdefault("info", {})[_ENABLED] = True if on is None else on
    sa_event.listen(factory, "after_flush", _after_flush)
    sa_event.listen(factory, "before_commit", _before_commit)
    sa_event.listen(factory, "after_commit", _after_commit)
    sa_event.listen(factory, "after_soft_rollback", _after_rollback)


def enabled(session: Session, workspace_id: int = DEFAULT_WORKSPACE_ID) -> bool:
    """Whether the workspace's changes in this session become events."""
    on = session.info.get(_ENABLED)
    return bool(on(workspace_id, session) if callable(on) else on)


def emit(session: Session, type: str, lead: Lead, data: dict[str, Any], at: datetime) -> None:
    """Add one event to the outbox now (for changes the ORM doesn't see). Does nothing when the
    lead's workspace has events off."""
    if not enabled(session, lead.workspace_id):
        return
    session.add(_event(type, lead, data, at))


def emit_knowledge_changed(
    session: Session,
    version: str,
    files: list[str],
    how: str,
    at: datetime,
    *,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
    on: bool | None = None,
) -> None:
    """A new knowledge version went live (BW-88): its id, the files that changed and how
    (`save`, `reload`, `restore`, `start` for files changed in the folder while Wingman was
    down, `refresh` for offerings fetched again from `offerings_url`, or `sent` for offerings
    the business's own system sent or forgot over the API (BW-130); those two with no files).
    Not about a lead. Does nothing when events are off."""
    data = {"version": version, "files": files, "how": how}
    emit_global(session, "knowledge.changed", data, at, workspace_id=workspace_id, on=on)


def emit_knowledge_synced(
    session: Session,
    version: str,
    commit: str,
    at: datetime,
    *,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
    on: bool | None = None,
) -> None:
    """The knowledge was synced from its GitHub repo (BW-111): the commit now live and the
    knowledge version it went live as. Sent with the version kept for it. Does nothing when
    events are off."""
    data = {"version": version, "commit": commit}
    emit_global(session, "knowledge.synced", data, at, workspace_id=workspace_id, on=on)


def emit_global(
    session: Session,
    type: str,
    data: dict[str, Any],
    at: datetime,
    *,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
    on: bool | None = None,
) -> None:
    """Add one event about no lead (`lead` null): knowledge, setup and templates (BW-88, BW-89).
    Does nothing when the workspace's events are off; `on` False writes none anyway."""
    if not (enabled(session, workspace_id) if on is None else on):
        return
    event_id = str(uuid.uuid4())
    session.add(
        Event(
            workspace_id=workspace_id,
            event_id=event_id,
            type=type,
            lead_id=None,
            payload={
                "id": event_id,
                "type": type,
                "created_at": _iso(at),
                "lead": None,
                "data": data,
            },
        )
    )


def message_data(message: Message) -> dict[str, Any]:
    return {
        "id": message.id,
        "external_id": message.external_id,
        "direction": message.direction,
        "sender": message.sender,
        "kind": message.kind,
        "text": message.body,
        "template": message.template,
        "buttons": message.buttons,
        "draft_id": message.draft_id,
        "sent_at": _iso(message.created_at),
        "delivery_status": message.delivery_status,
    }


def _after_flush(session: Session, _context) -> None:
    """Remember each lead, message and draft this transaction touched, with the draft's status
    before its first change here ("new" for one created here)."""
    seen: dict[int, tuple[Any, str | None]] = session.info.setdefault(_SEEN, {})
    for obj in session.new:
        if type(obj) in _RANK:
            seen.setdefault(id(obj), (obj, "new"))
    for obj in session.dirty:
        if isinstance(obj, Draft) and id(obj) not in seen:
            history = inspect(obj).attrs.status.history
            if history.has_changes() and history.deleted:
                seen[id(obj)] = (obj, history.deleted[0])


def _before_commit(session: Session) -> None:
    # Also fired when a savepoint is released: only the outermost commit decides.
    if session.in_nested_transaction():
        return
    session.flush()  # so what was changed since the last flush is seen too
    seen = session.info.pop(_SEEN, {})
    # A savepoint that rolled back took its objects with it.
    touched = [(obj, before) for obj, before in seen.values() if inspect(obj).persistent]
    on = {w: enabled(session, w) for w in {obj.workspace_id for obj, _ in touched}}
    touched = [(obj, before) for obj, before in touched if on[obj.workspace_id]]
    touched.sort(key=lambda item: (_RANK[type(item[0])], item[0].id))
    for obj, before in touched:
        made = _event_for(session, obj, before)
        if made is not None:
            session.add(made)


def _forget(session: Session) -> None:
    # Also after every outermost commit (`_after_commit`): one made with events off (BW-129:
    # they can be turned on at any time) flushes after `_before_commit`, and what it touched
    # must not become events at a later commit of the same session.
    session.info.pop(_SEEN, None)


def _after_commit(session: Session) -> None:
    # Also fired when a savepoint is released, which leaves the outer transaction going.
    if not session.in_nested_transaction():
        _forget(session)


def _after_rollback(session: Session, previous_transaction) -> None:
    # Only the outermost transaction rolling back undoes everything. A savepoint, or the inner
    # transaction of a flush that failed inside one (not marked nested, but it has a parent),
    # leaves the outer transaction's changes standing; objects it created are no longer
    # persistent and are skipped at commit.
    if previous_transaction.parent is None:
        _forget(session)


def _event_for(session: Session, obj: Any, before: str | None) -> Event | None:
    if isinstance(obj, Lead):
        return _event("lead.created", obj, {}, obj.created_at)
    lead = get_in_workspace(session, Lead, obj.lead_id, obj.workspace_id)
    if isinstance(obj, Message):
        kind = "message.received" if obj.direction == "in" else "message.sent"
        return _event(kind, lead, {"message": message_data(obj)}, obj.created_at)
    if isinstance(obj, LeadSignal):
        return _event("lead.insight", lead, _insight(session, obj), obj.created_at)
    if isinstance(obj, LeadInterest):
        return _event("lead.interest_changed", lead, _interest(obj), obj.created_at)
    if isinstance(obj, LeadStage):
        return _event("lead.stage_changed", lead, _stage(obj), obj.created_at)
    if isinstance(obj, LeadOutcome):
        return _event("lead.outcome_recorded", lead, _outcome(obj), obj.created_at)
    if isinstance(obj, LeadConversion):
        return _event("lead.converted", lead, _conversion(obj), obj.converted_at)
    status = obj.status
    if before == "new":
        if status == "pending":
            return _event(
                "draft.needs_approval",
                lead,
                {"draft": _draft_waiting(obj)},
                obj.created_at,
            )
        if status != "auto_sent":
            return None  # discarded before anyone saw it
    elif before != "pending" or status == "pending":
        return None
    return _event("draft.decided", lead, {"draft": _draft_decided(obj)}, obj.decided_at or utcnow())


def _insight(session: Session, signal: LeadSignal) -> dict[str, Any]:
    before = session.scalar(
        for_workspace(select(LeadSignal), LeadSignal, signal.workspace_id)
        .where(
            LeadSignal.lead_id == signal.lead_id,
            LeadSignal.type == signal.type,
            LeadSignal.id < signal.id,
        )
        .order_by(LeadSignal.id.desc())
        .limit(1)
    )
    return {
        "signal": {
            "type": signal.type,
            "strength": signal.strength,
            "kind": signal.kind,
            # Kept for systems built before kinds (BW-75): the kind of an objection, else null.
            "objection": _objection(signal),
            "quote": signal.quote,
            "message_id": signal.message_id,
            "draft_id": signal.draft_id,
            "noticed_at": _iso(signal.created_at),
        },
        "previous": (
            {"strength": before.strength, "kind": before.kind, "objection": _objection(before)}
            if before
            else None
        ),
    }


def _outcome(row: LeadOutcome) -> dict[str, Any]:
    return {
        "outcome": {
            "outcome": row.outcome,
            "reason": row.reason,
            "stage": row.stage,
            "source": row.source,
            "external_id": row.external_id,
            "recorded_at": _iso(row.created_at),
        }
    }


def _conversion(row: LeadConversion) -> dict[str, Any]:
    return {
        "conversion": {
            "offering_id": row.offering_id or None,
            "how": row.how,
            "message_id": row.message_id,
            "converted_at": _iso(row.converted_at),
        }
    }


def _stage(move: LeadStage) -> dict[str, Any]:
    return {
        "stage": {"id": move.stage, "reason": move.reason, "entered_at": _iso(move.entered_at)},
        "previous": {"id": move.previous_stage} if move.previous_stage else None,
    }


def _interest(snapshot: LeadInterest) -> dict[str, Any]:
    previous = None
    if snapshot.previous_level is not None:
        previous = {
            "level": snapshot.previous_level,
            "reasons": list(snapshot.previous_reasons or []),
        }
    return {
        "interest": {
            "level": snapshot.level,
            "reasons": list(snapshot.reasons or []),
            "rules_version": snapshot.rules_version,
            "at": _iso(snapshot.created_at),
        },
        "previous": previous,
    }


def _objection(signal: LeadSignal) -> str | None:
    return signal.kind if signal.type == "objection" else None


def _draft_waiting(draft: Draft) -> dict[str, Any]:
    return {
        "id": draft.id,
        "reply": draft.reply,
        "buttons": draft.buttons,
        "categories": list(draft.categories or []),
        "needs_human": draft.needs_human,
        "reason": draft.needs_human_reason,
        "check_failures": [f.get("code") for f in draft.check_failures or []],
        "send_error": draft.send_error,
        "covers_up_to_message_id": draft.covers_up_to_message_id,
        "created_at": _iso(draft.created_at),
    }


def _draft_decided(draft: Draft) -> dict[str, Any]:
    return {
        "id": draft.id,
        "status": draft.status,
        "reply": draft.reply,
        "final_text": draft.final_text,
        "categories": list(draft.categories or []),
        "decided_at": _iso(draft.decided_at),
        "decided_by": draft.decided_by,
    }


def _event(type: str, lead: Lead, data: dict[str, Any], at: datetime | None) -> Event:
    event_id = str(uuid.uuid4())
    return Event(
        workspace_id=lead.workspace_id,
        event_id=event_id,
        type=type,
        lead_id=lead.id,
        payload={
            "id": event_id,
            "type": type,
            "created_at": _iso(at or utcnow()),
            "lead": {
                "id": lead.id,
                "channel": lead.channel,
                "external_id": lead.external_id,
                "display_name": lead.display_name,
                "source": lead.source,
            },
            "data": data,
        },
    )


def _iso(at: datetime | None) -> str | None:
    return at.isoformat() if at is not None else None
