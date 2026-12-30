"""How long Wingman waits after a lead's last message before drafting a reply.

A lead often sends several short messages in a row; waiting lets one draft answer them all. The
owner's choice on the Settings page is stored in the database, so it survives restarts and
applies to the next message without one. With no choice stored, `debounce_seconds` from the
knowledge's settings.yaml applies.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.db.models import ReplyWaitSetting
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace

# Five minutes: past that a lead is left waiting long after they stopped typing.
MAX_SECONDS = 300


@dataclass(frozen=True)
class ReplyWait:
    seconds: int
    # False when the value comes from settings.yaml.
    from_settings_page: bool


def _row(session: Session, workspace_id: int) -> ReplyWaitSetting | None:
    """The workspace's only row, if it has one."""
    return session.scalar(for_workspace(select(ReplyWaitSetting), ReplyWaitSetting, workspace_id))


def stored_seconds(session: Session, workspace_id: int = DEFAULT_WORKSPACE_ID) -> int | None:
    row = _row(session, workspace_id)
    return None if row is None else row.seconds


def current_wait(
    session: Session, knowledge_seconds: int, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> ReplyWait:
    stored = stored_seconds(session, workspace_id)
    if stored is None:
        return ReplyWait(knowledge_seconds, from_settings_page=False)
    return ReplyWait(stored, from_settings_page=True)


def save_wait(
    session: Session, raw: str, *, now: datetime, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> int:
    """Store the owner's choice from the form. Raises ValueError, in words for the owner, for
    anything but a whole number of seconds from 0 to `MAX_SECONDS`."""
    text = raw.strip()
    if not text.isdigit() or int(text) > MAX_SECONDS:
        raise ValueError(
            f"The wait must be a whole number of seconds from 0 to {MAX_SECONDS}, not '{text}'."
        )
    seconds = int(text)
    row = _row(session, workspace_id)
    if row is None:
        session.add(ReplyWaitSetting(workspace_id=workspace_id, seconds=seconds, changed_at=now))
    else:
        row.seconds, row.changed_at = seconds, now
    session.commit()
    return seconds


def clear_wait(session: Session, workspace_id: int = DEFAULT_WORKSPACE_ID) -> None:
    """Forget the owner's choice: settings.yaml applies again."""
    row = _row(session, workspace_id)
    if row is not None:
        session.delete(row)
    session.commit()
