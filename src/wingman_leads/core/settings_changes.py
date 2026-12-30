"""Changing how Wingman behaves, from the Settings page or the API (BW-90), with a history.

Each change goes through the setter the page always used (`automation.set_mode`,
`template_sends.set_mode`, `drafting.save_choice`, `reply_wait.save_wait`/`clear_wait`), which
validates and commits. Before calling it, the change is added to the session as a
`SettingsChange` row (with who made it) and a `settings.changed` event, so they are written in
the setter's own commit, or not at all when the setter refuses (the caller rolls back). A change
that leaves the setting as it was is neither kept nor sent.

A workspace's own settings (BW-120) are changed through `core/workspace_settings.py`, which keeps
the change with `record`, as setting `workspace`.

What the host does to a workspace (BW-121, core/workspaces.py) is kept the same way, as settings
`workspace_status` and `api_key`, and sent to nobody.

A switch to automatic before the category or stage is ready is marked `forced`: the page allows
it, as it always has; the API refuses it unless asked to force it.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.core import automation, events, template_sends
from wingman_leads.core.drafting import current_choice, save_choice
from wingman_leads.core.reply_wait import clear_wait, current_wait, save_wait, stored_seconds
from wingman_leads.db.models import SettingsChange
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.models import Knowledge
from wingman_leads.settings import WorkspaceFields

DASHBOARD = "dashboard"


@dataclass(frozen=True)
class Who:
    """Who made a change: an API key (its id and name), or the dashboard."""

    by: str = DASHBOARD
    api_key_id: int | None = None


def category_mode(
    session: Session,
    category_id: str,
    mode: str,
    *,
    k: Knowledge,
    now: datetime,
    who: Who,
    ready: bool,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
    events_on: bool | None = None,
) -> None:
    """Raises ValueError as `automation.set_mode` does."""
    before = _category_mode(session, k, category_id, workspace_id)
    _note(
        session,
        "category_mode",
        category_id,
        {"mode": before},
        {"mode": mode},
        who,
        now,
        forced=mode == "auto" and not ready,
        workspace_id=workspace_id,
        events_on=events_on,
    )
    _apply(
        session,
        lambda: automation.set_mode(
            session, category_id, mode, k=k, now=now, workspace_id=workspace_id
        ),
    )


def stage_mode(
    session: Session,
    stage_id: str,
    mode: str,
    *,
    k: Knowledge,
    now: datetime,
    who: Who,
    ready: bool,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
    events_on: bool | None = None,
) -> None:
    """Raises ValueError as `template_sends.set_mode` does."""
    before = _stage_mode(session, stage_id, workspace_id)
    _note(
        session,
        "stage_mode",
        stage_id,
        {"mode": before},
        {"mode": mode},
        who,
        now,
        forced=mode == "auto" and not ready,
        workspace_id=workspace_id,
        events_on=events_on,
    )
    _apply(
        session,
        lambda: template_sends.set_mode(
            session, stage_id, mode, k=k, now=now, workspace_id=workspace_id
        ),
    )


def drafting(
    session: Session,
    settings: WorkspaceFields,
    model: str,
    effort: str,
    *,
    now: datetime,
    who: Who,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
    events_on: bool | None = None,
) -> None:
    """Raises ValueError as `drafting.save_choice` does."""
    choice = current_choice(session, settings, workspace_id)
    before = {"model": choice.model, "effort": choice.effort}
    _note(
        session,
        "drafting",
        None,
        before,
        {"model": model, "effort": effort},
        who,
        now,
        workspace_id=workspace_id,
        events_on=events_on,
    )
    _apply(session, lambda: save_choice(session, model, effort, now=now, workspace_id=workspace_id))


def reply_wait(
    session: Session,
    seconds: str | None,
    *,
    knowledge_seconds: int,
    now: datetime,
    who: Who,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
    events_on: bool | None = None,
) -> None:
    """`seconds` None clears the page's value (settings.yaml applies again). Raises ValueError
    as `reply_wait.save_wait` does."""
    before = _wait(session, knowledge_seconds, workspace_id)
    if seconds is None:
        after = {"seconds": knowledge_seconds, "from_settings_page": False}
        _note(
            session,
            "reply_wait",
            None,
            before,
            after,
            who,
            now,
            workspace_id=workspace_id,
            events_on=events_on,
        )
        _apply(session, lambda: clear_wait(session, workspace_id))
        return
    text = seconds.strip()
    after = {"seconds": int(text) if text.isdigit() else text, "from_settings_page": True}
    _note(
        session,
        "reply_wait",
        None,
        before,
        after,
        who,
        now,
        workspace_id=workspace_id,
        events_on=events_on,
    )
    _apply(session, lambda: save_wait(session, text, now=now, workspace_id=workspace_id))


def history(session: Session, workspace_id: int, limit: int = 100) -> list[SettingsChange]:
    """The workspace's latest changes, newest first."""
    query = (
        for_workspace(select(SettingsChange), SettingsChange, workspace_id)
        .order_by(SettingsChange.id.desc())
        .limit(limit)
    )
    return list(session.scalars(query))


def _category_mode(session: Session, k: Knowledge, category_id: str, workspace_id: int) -> str:
    stored = automation._stored_modes(session, workspace_id).get(category_id, "approval")
    category = next((c for c in k.categories if c.id == category_id), None)
    return "approval" if category is not None and category.sensitive else stored


def _stage_mode(session: Session, stage_id: str, workspace_id: int) -> str:
    return template_sends._stored_modes(session, workspace_id).get(stage_id, "approval")


def _wait(session: Session, knowledge_seconds: int, workspace_id: int) -> dict[str, Any]:
    wait = current_wait(session, knowledge_seconds, workspace_id)
    return {
        "seconds": wait.seconds,
        "from_settings_page": stored_seconds(session, workspace_id) is not None,
    }


def _note(
    session: Session,
    setting: str,
    target: str | None,
    before: dict[str, Any],
    after: dict[str, Any],
    who: Who,
    now: datetime,
    *,
    forced: bool = False,
    workspace_id: int,
    events_on: bool | None,
) -> None:
    if before != after:
        record(
            session,
            setting,
            target,
            before,
            after,
            who,
            now,
            forced=forced,
            workspace_id=workspace_id,
            events_on=events_on,
        )


def record(
    session: Session,
    setting: str,
    target: str | None,
    before: dict[str, Any],
    after: dict[str, Any],
    who: Who,
    now: datetime,
    *,
    forced: bool = False,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
    events_on: bool | None = None,
) -> None:
    """Add a change and its event to the session, for the caller to commit with the change
    itself. `events_on`: see `events.emit_global`."""
    session.add(
        SettingsChange(
            workspace_id=workspace_id,
            at=now,
            setting=setting,
            target=target,
            before=before,
            after=after,
            by=who.by,
            api_key_id=who.api_key_id,
            forced=forced,
        )
    )
    events.emit_global(
        session,
        "settings.changed",
        {
            "setting": setting,
            "target": target,
            "before": before,
            "after": after,
            "by": who.by,
            "forced": forced,
        },
        now,
        workspace_id=workspace_id,
        on=events_on,
    )


def _apply(session: Session, setter) -> None:
    """Run the setter, which commits the change with what `_note` added; on a refusal, nothing
    is kept."""
    try:
        setter()
    except Exception:
        session.rollback()
        raise
