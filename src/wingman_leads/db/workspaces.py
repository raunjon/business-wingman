"""Which workspaces background work is done for, and locks of one workspace each (BW-124).

A workspace is active unless its row says it is suspended; the default one is there even when it
has no row. A pass lists the active ones with `active_ids` and asks again (`is_active` inside a
statement, `active` under a lock) just before it acts for one: it can be suspended in between.
"""

import threading

from sqlalchemy import ColumnElement, Select, exists, select
from sqlalchemy.orm import Session

from wingman_leads.db.models import Workspace
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID


def active_ids(session: Session) -> list[int]:
    """Every active workspace, the default first."""
    found = {DEFAULT_WORKSPACE_ID, *session.scalars(select(Workspace.id))}
    return sorted(found - set(session.scalars(suspended_ids())))


def suspended_ids() -> Select[tuple[int]]:
    """The suspended workspaces, as a query to run or to use in another's condition."""
    return select(Workspace.id).where(Workspace.status == "suspended")


def is_active(workspace_id: int) -> ColumnElement[bool]:
    """A condition for a statement: the workspace isn't suspended as the statement runs."""
    return ~exists().where(Workspace.id == workspace_id, Workspace.status == "suspended")


def active(session: Session, workspace_id: int) -> bool:
    """Whether the workspace is active now, read from the database."""
    return bool(session.scalar(select(is_active(workspace_id))))


class WorkspaceLocks:
    """A lock for each workspace: `with locks(workspace_id):`. For work that can wait on somebody
    else's server (Meta, GitHub, an events address), so one workspace's never holds up another's.
    Wingman is one process (decision 77), so a lock in memory is enough."""

    def __init__(self) -> None:
        self._locks: dict[int, threading.Lock] = {}

    def __call__(self, workspace_id: int) -> threading.Lock:
        return self._locks.setdefault(workspace_id, threading.Lock())
