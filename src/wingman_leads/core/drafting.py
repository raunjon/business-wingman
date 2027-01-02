"""Which Claude model and effort drafts are written with.

The owner's choice on the Settings page is stored in the database, so it survives restarts and
redeploys and applies to the next draft without one. With no choice stored, the workspace's
`WINGMAN_MODEL` and `WINGMAN_EFFORT` settings (core/workspace_settings.py) give the starting
values, and without `WINGMAN_MODEL` the cheapest supported model is used.
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.assistant.models import (
    CHEAPEST,
    EFFORTS,
    SUPPORTED_MODELS,
    DraftingChoice,
    supported_model,
)
from wingman_leads.db.models import DraftingSetting
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.settings import WorkspaceFields


def _row(session: Session, workspace_id: int) -> DraftingSetting | None:
    """The workspace's only row, if it has one."""
    return session.scalar(for_workspace(select(DraftingSetting), DraftingSetting, workspace_id))


def starting_choice(settings: WorkspaceFields) -> DraftingChoice:
    """What drafts use before the owner has chosen anything."""
    return DraftingChoice(settings.wingman_model or CHEAPEST.id, settings.wingman_effort)


def current_choice(
    session: Session, settings: WorkspaceFields, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> DraftingChoice:
    row = _row(session, workspace_id)
    # A stored model that this version no longer supports falls back to the starting values,
    # rather than failing every draft.
    if row is None or supported_model(row.model) is None:
        return starting_choice(settings)
    return DraftingChoice(row.model, row.effort)


def save_choice(
    session: Session,
    model: str,
    effort: str,
    *,
    now: datetime,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> DraftingChoice:
    """Store the owner's choice. Raises ValueError, in words for the owner, for anything that
    isn't a supported model and effort."""
    if supported_model(model) is None:
        names = ", ".join(m.name for m in SUPPORTED_MODELS)
        raise ValueError(f"'{model}' is not a model Wingman supports. Choose one of: {names}.")
    if effort not in EFFORTS:
        raise ValueError(f"'{effort}' is not an effort level. Choose low, medium or high.")
    row = _row(session, workspace_id)
    if row is None:
        row = DraftingSetting(
            workspace_id=workspace_id,
            model=model,
            effort=effort,
            changed_at=now,
        )
        session.add(row)
    else:
        row.model, row.effort, row.changed_at = model, effort, now
    session.commit()
    return DraftingChoice(model, effort)  # type: ignore[arg-type]
