"""Earned automation: how each question category's drafts fare, and its approval/auto mode.

A category is offered for automatic sending only once the owner has shown, by sending its drafts
unchanged, that they trust them. Sensitive categories always go to a person.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import get_args

from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.db.models import CategoryMode, CategorySetting, Draft
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace
from wingman_leads.knowledge.models import Knowledge

MIN_DECIDED = 20
MIN_UNEDITED_RATE = 0.9

# The owner's verdict on a draft. Automatic sends, superseded and expired drafts are not
# verdicts, so they never count either way.
_OUTCOMES = {
    "sent": "sent_unedited",
    "sent_edited": "sent_edited",
    "replied_by_owner": "replied_myself",
    "handled_outside": "handled_outside",
}


@dataclass(frozen=True)
class CategoryStats:
    category_id: str
    sensitive: bool
    # The mode in effect: a sensitive category is always "approval", whatever is stored.
    mode: CategoryMode
    decided: int
    sent_unedited: int
    sent_edited: int
    replied_myself: int
    handled_outside: int
    # sent_unedited / decided; None until the owner has decided at least one draft.
    unedited_rate: float | None
    ready_for_auto: bool


def category_stats(
    session: Session,
    k: Knowledge,
    *,
    min_decided: int = MIN_DECIDED,
    min_unedited_rate: float = MIN_UNEDITED_RATE,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> list[CategoryStats]:
    """One row per category in the knowledge folder, in its order.

    A draft counts once in each category it carries. `decided` is every draft the owner acted on
    (sent as is, edited, replied themselves, handled outside), so only drafts sent unchanged
    raise the rate. `ready_for_auto` when the category is on approval, not sensitive, and has at
    least `min_decided` decided drafts with an unedited rate of `min_unedited_rate` or more.
    """
    counts: dict[str, dict[str, int]] = {
        c.id: dict.fromkeys(_OUTCOMES.values(), 0) for c in k.categories
    }
    rows = session.execute(
        for_workspace(select(Draft.status, Draft.categories), Draft, workspace_id).where(
            Draft.status.in_(_OUTCOMES)
        )
    )
    for status, categories in rows:
        for category_id in set(categories or ()):
            if category_id in counts:
                counts[category_id][_OUTCOMES[status]] += 1

    stored = _stored_modes(session, workspace_id)
    result = []
    for category in k.categories:
        c = counts[category.id]
        decided = sum(c.values())
        rate = c["sent_unedited"] / decided if decided else None
        mode: CategoryMode = (
            "approval" if category.sensitive else stored.get(category.id, "approval")
        )
        ready = (
            not category.sensitive
            and mode == "approval"
            and decided >= min_decided
            and rate is not None
            and rate >= min_unedited_rate
        )
        result.append(
            CategoryStats(
                category_id=category.id,
                sensitive=category.sensitive,
                mode=mode,
                decided=decided,
                sent_unedited=c["sent_unedited"],
                sent_edited=c["sent_edited"],
                replied_myself=c["replied_myself"],
                handled_outside=c["handled_outside"],
                unedited_rate=rate,
                ready_for_auto=ready,
            )
        )
    return result


def set_mode(
    session: Session,
    category_id: str,
    mode: CategoryMode,
    *,
    k: Knowledge,
    now: datetime,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> None:
    """Switch a category between "approval" and "auto", and commit.

    Raises `ValueError` for a category not in the knowledge folder, an unknown mode, or "auto"
    on a sensitive category. Setting a sensitive category to "approval" is allowed, to clear a
    stale "auto" left from before it was marked sensitive.
    """
    if mode not in get_args(CategoryMode):
        raise ValueError(f"unknown mode {mode!r}; use 'approval' or 'auto'")
    category = next((c for c in k.categories if c.id == category_id), None)
    if category is None:
        raise ValueError(f"no category {category_id!r} in the knowledge folder")
    if mode == "auto" and category.sensitive:
        raise ValueError(
            f"{category_id!r} is a sensitive category; its replies always go to a person"
        )
    try:
        key = (workspace_id, category_id)
        setting = get_in_workspace(session, CategorySetting, key, workspace_id)
        if setting is None:
            session.add(
                CategorySetting(
                    workspace_id=workspace_id,
                    category_id=category_id,
                    mode=mode,
                    changed_at=now,
                )
            )
        else:
            setting.mode = mode
            setting.changed_at = now
        session.commit()
    except Exception:
        session.rollback()
        raise


def _stored_modes(session: Session, workspace_id: int) -> dict[str, CategoryMode]:
    return dict(
        session.execute(
            for_workspace(
                select(CategorySetting.category_id, CategorySetting.mode),
                CategorySetting,
                workspace_id,
            )
        ).all()
    )
