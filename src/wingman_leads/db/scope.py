"""Keeping each workspace's rows apart (BW-119).

Every table that holds business data has a `workspace_id`. Every query on one goes through
`for_workspace` (or `get_in_workspace` for a row by its key), and every insert sets
`workspace_id`; `tests/db/test_scope.py` fails for one that doesn't. An API call's workspace is its
key's (BW-121, `web.api.workspace_of`), and a background pass goes over the active ones (BW-124,
`db/workspaces.py`); a dashboard page's is the one chosen in its header (BW-126,
`web.page_workspace.workspace_of`).
"""

from typing import Any

# The workspace an existing database's rows were put in (migration 0036).
DEFAULT_WORKSPACE_ID = 1


def for_workspace[S](statement: S, model: Any, workspace_id: int) -> S:
    """`statement` (a select, update, delete or exists) on only `workspace_id`'s rows of
    `model`, a mapped class or an alias of one.

    A model that is outer-joined must not be the one named here (the condition would drop the
    rows with no match); its rows are reached through one that is.
    """
    return statement.where(model.workspace_id == workspace_id)  # type: ignore[attr-defined]


def get_in_workspace(session, model: Any, key: Any, workspace_id: int, **options: Any) -> Any:
    """`session.get` for a row of `workspace_id`: None when the row is another workspace's, as
    if it didn't exist."""
    row = session.get(model, key, **options)
    return row if row is not None and row.workspace_id == workspace_id else None
