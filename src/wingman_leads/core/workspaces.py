"""Making, suspending and resuming workspaces, and their keys, for the host (BW-121): what the
admin API (`web/admin_api.py`) and `wingman workspaces` (`cli.py`) both do.

A new workspace has a first key, named `operator`, and only the settings it was given: nothing of
the default workspace's or `.env`'s. Its categories and stages have no settings rows, as the
default workspace had none when it was installed: with no row, a category or stage waits for
approval.

Suspending refuses the workspace's keys (`403 workspace_suspended`) and keeps all its data. There
is no deleting.

Each change is kept in the workspace's own settings history, in the change's own commit, and
logged. No event is sent: the only events address outside a workspace's own is the default
workspace's, a business like any other, which mustn't hear about the others.
"""

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from wingman_leads.core import api_keys, settings_changes
from wingman_leads.core.settings_changes import Who
from wingman_leads.core.workspace_settings import WorkspaceSettings
from wingman_leads.db.models import ApiKey, Lead, Workspace, WorkspaceStatus
from wingman_leads.db.scope import for_workspace, get_in_workspace

log = logging.getLogger(__name__)

FIRST_KEY = "operator"
SLUG = r"^[a-z0-9]+(-[a-z0-9]+)*$"
SLUG_MAX = 64
NAME_MAX = 255


class SlugTaken(ValueError):
    """Another workspace has this slug."""


@dataclass(frozen=True)
class Overview:
    workspace: Workspace
    # What is stored, by name; a secret as its hint.
    settings: dict[str, str]
    # Live ones first.
    keys: list[ApiKey]
    last_activity_at: datetime | None


def create(
    session: Session,
    settings: WorkspaceSettings,
    slug: str,
    name: str,
    changes: dict[str, Any],
    *,
    who: Who,
    now: datetime,
) -> tuple[Workspace, ApiKey, str]:
    """A new workspace, its first key and that key's secret (the only time it is known), all in
    one commit. Raises `SlugTaken`, `ValueError` for a slug or name that won't do, and
    `InvalidSettings`; then nothing is written."""
    name = " ".join(name.split())
    if len(slug) > SLUG_MAX or not re.fullmatch(SLUG, slug):
        raise ValueError(
            f"A slug is lower-case letters, digits and single hyphens, at most {SLUG_MAX} "
            "characters, such as acme-events."
        )
    if not name or len(name) > NAME_MAX:
        raise ValueError(f"Give the workspace a name of at most {NAME_MAX} characters.")
    # Taken before the first write (`changing` says why).
    with settings.changing():
        try:
            if get(session, slug) is not None:
                raise _taken(slug)
            workspace = Workspace(slug=slug, name=name, status="active", created_at=now)
            session.add(workspace)
            try:
                session.flush()
            except IntegrityError:
                # Made by another request since the check.
                raise _taken(slug) from None
            _record(
                session, workspace, "workspace_status", None, {}, {"status": "active"}, who, now
            )
            key, secret = _add_key(session, workspace, FIRST_KEY, who, now)
            settings.save(session, workspace.id, changes, who=who, now=now)  # commits it all
        except Exception:
            session.rollback()
            raise
    log.info("workspace '%s' created by %s", slug, who.by)
    return workspace, key, secret


def get(session: Session, slug: str) -> Workspace | None:
    return session.scalar(select(Workspace).where(Workspace.slug == slug))


def every(session: Session) -> list[Workspace]:
    """Every workspace, the oldest (the default) first."""
    return list(session.scalars(select(Workspace).order_by(Workspace.id)))


def overview(session: Session, settings: WorkspaceSettings, workspace: Workspace) -> Overview:
    return Overview(
        workspace=workspace,
        settings=settings.shown(session, workspace.id),
        keys=api_keys.all_keys(session, workspace.id),
        last_activity_at=last_activity(session, workspace.id),
    )


def last_activity(session: Session, workspace_id: int) -> datetime | None:
    """When one of the workspace's keys last called the API, or a lead last wrote if later."""
    called = session.scalar(
        for_workspace(select(func.max(ApiKey.last_used_at)), ApiKey, workspace_id)
    )
    wrote = session.scalar(
        for_workspace(select(func.max(Lead.last_inbound_at)), Lead, workspace_id)
    )
    return max((at for at in (called, wrote) if at is not None), default=None)


def set_status(
    session: Session, workspace: Workspace, status: WorkspaceStatus, *, who: Who, now: datetime
) -> None:
    """Suspend or resume the workspace and commit. One that is so already stays as it is, with
    nothing recorded."""
    changed = session.execute(
        update(Workspace)
        .where(Workspace.id == workspace.id, Workspace.status != status)
        .values(status=status)
        .execution_options(synchronize_session=False)
    ).rowcount
    if changed:
        before = "active" if status == "suspended" else "suspended"
        _record(
            session,
            workspace,
            "workspace_status",
            None,
            {"status": before},
            {"status": status},
            who,
            now,
        )
    session.commit()
    session.refresh(workspace)
    if changed:
        log.info("workspace '%s' is %s, by %s", workspace.slug, status, who.by)


def create_key(
    session: Session, workspace: Workspace, name: str, *, who: Who, now: datetime
) -> tuple[ApiKey, str]:
    """Another key of the workspace, and its secret. Commits. Raises `ValueError` for a name that
    won't do."""
    key, secret = _add_key(session, workspace, name, who, now)
    session.commit()
    log.info("workspace '%s': key %d created by %s", workspace.slug, key.id, who.by)
    return key, secret


def revoke_key(
    session: Session, workspace: Workspace, key_id: int, *, who: Who, now: datetime
) -> ApiKey | None:
    """Revoke one of the workspace's keys at once and commit; None if it has no such key."""
    key = get_in_workspace(session, ApiKey, key_id, workspace.id)
    if key is None or key.revoked_at is not None:
        return key
    before, after = {"hint": key.hint, "revoked": False}, {"hint": key.hint, "revoked": True}
    _record(session, workspace, "api_key", key.name, before, after, who, now)
    api_keys.revoke(session, workspace.id, key_id, now)  # commits both
    log.info("workspace '%s': key %d revoked by %s", workspace.slug, key.id, who.by)
    return key


def _add_key(
    session: Session, workspace: Workspace, name: str, who: Who, now: datetime
) -> tuple[ApiKey, str]:
    key, secret = api_keys.add(session, workspace.id, name, now)
    after = {"hint": key.hint, "revoked": False}
    _record(session, workspace, "api_key", key.name, {}, after, who, now)
    return key, secret


def _record(
    session: Session,
    workspace: Workspace,
    setting: str,
    target: str | None,
    before: dict[str, Any],
    after: dict[str, Any],
    who: Who,
    now: datetime,
) -> None:
    settings_changes.record(
        session,
        setting,
        target,
        before,
        after,
        who,
        now,
        workspace_id=workspace.id,
        events_on=False,
    )


def _taken(slug: str) -> SlugTaken:
    return SlugTaken(f"There is already a workspace '{slug}'.")
