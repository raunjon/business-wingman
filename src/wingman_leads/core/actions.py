"""What the owner does with a draft: Send, Edit then send, Reply myself, Handled outside.

Each action is recorded on the draft (status, what was actually sent, when it was decided), so
later stats can tell how often a category's drafts go out unedited.

Every action locks the lead row first, the same lock `process_due` takes when it publishes a
draft and `receive_inbound` takes when a message arrives, so an owner action, a new message and
a publishing draft never interleave: whichever commits first is what the others see.

Each action is one unit of work and commits it. On an error nothing is committed, except that a
draft whose 24-hour window has closed is saved as `expired` before `WindowClosed` is raised.

`decided_by` records who acted: "desk" for the dashboard, or the name a business's system gave
through the approval API. Given a `draft_id`, Reply myself and Handled outside act only while
that draft is still pending, so a screen that has fallen behind can't close a lead that has
moved on.

The leads and drafts are those of the core's workspace (BW-123), and what is sent goes through its
channels; another workspace's id raises `LookupError`, like an unknown one.
"""

from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from wingman_leads.core.messaging import MessagingCore, WindowClosed
from wingman_leads.db.models import Draft, Lead, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace

_WHY_NOT_PENDING = {
    "sent": "it has already been sent",
    "sent_edited": "it has already been sent (edited)",
    "auto_sent": "it was already sent automatically",
    "replied_by_owner": "you already replied to this lead yourself",
    "handled_outside": "it was marked as handled outside the chat",
    "superseded": "the lead wrote again since it was drafted; a new draft will cover everything",
    "expired": "the 24-hour reply window closed before it was sent",
}


class DraftNotPending(Exception):
    """The draft is no longer waiting for the owner, so acting on it would send twice or send
    an outdated answer."""

    def __init__(self, draft_id: int, status: str):
        self.draft_id = draft_id
        self.status = status
        why = _WHY_NOT_PENDING.get(status, f"its status is '{status}'")
        super().__init__(f"This draft can't be sent: {why} (status: {status}).")


def approve(
    session: Session,
    draft_id: int,
    *,
    core: MessagingCore,
    now: datetime,
    final_text: str | None = None,
    decided_by: str = "desk",
    without_buttons: bool = False,
) -> None:
    """Send a pending draft as the owner: as drafted, or with the owner's edit (`final_text`).

    A draft's tap buttons (BW-94) go with it, edited text or not, unless `without_buttons`.

    The draft becomes `sent`, or `sent_edited` when the edit differs from the reply (ignoring
    surrounding whitespace); `final_text` keeps what was actually sent next to the original.
    Raises `DraftNotPending` for any other status, `WindowClosed` (saving the draft as
    `expired`) outside the 24-hour window, and `ValueError` if there is no text to send.
    """
    lead_id = session.scalar(
        for_workspace(select(Draft.lead_id), Draft, core.workspace_id).where(Draft.id == draft_id)
    )
    if lead_id is None:
        raise LookupError(f"no draft with id {draft_id}")
    try:
        lead = _locked_lead(session, lead_id, core.workspace_id)
        # Read under the lock: another tap on Send may have just committed.
        draft = session.scalars(
            for_workspace(select(Draft), Draft, core.workspace_id)
            .where(Draft.id == draft_id)
            .execution_options(populate_existing=True)
        ).one()
        if draft.status != "pending":
            raise DraftNotPending(draft.id, draft.status)

        edited = (
            final_text is not None
            and final_text.strip() != ""
            and (final_text.strip() != draft.reply.strip())
        )
        text = (final_text if edited else draft.reply).strip()
        if not text:
            raise ValueError("this draft is empty; write a reply (Edit) before sending")

        if not core.window_open(lead, now):
            _expire(session, draft, lead, now)

        core.send_text(
            session,
            lead_id=lead.id,
            text=text,
            sender="owner",
            now=now,
            draft_id=draft.id,
            buttons=() if without_buttons else (draft.buttons or ()),
        )
        draft.status = "sent_edited" if edited else "sent"
        draft.final_text = text
        draft.decided_at = now
        draft.decided_by = decided_by
        _resolve(lead, draft.covers_up_to_message_id)
        session.commit()
    except WindowClosed:
        raise
    except Exception:
        session.rollback()
        raise


def reply_myself(
    session: Session,
    lead_id: int,
    text: str,
    *,
    core: MessagingCore,
    now: datetime,
    decided_by: str = "desk",
    draft_id: int | None = None,
) -> None:
    """The owner writes their own reply instead of using the draft.

    The text is sent as the owner; any pending draft becomes `replied_by_owner` (not used); a
    draft scheduled but not yet written is cancelled. Outside the 24-hour window raises
    `WindowClosed`: changing nothing, or with `draft_id`, saving that draft as `expired` (it
    can no longer be answered either way). With `draft_id`, raises `DraftNotPending` unless that
    draft of this lead is still pending.
    """
    try:
        lead = _locked_lead(session, lead_id, core.workspace_id)
        if draft_id is not None:
            draft = _pending_draft(session, lead, draft_id)
            if not core.window_open(lead, now):
                _expire(session, draft, lead, now)
        core.send_text(session, lead_id=lead.id, text=text, sender="owner", now=now)
        _close_lead(session, lead, "replied_by_owner", now, decided_by)
        session.commit()
    except Exception:
        # After `_expire` has committed there is nothing left to undo.
        session.rollback()
        raise


def handled_outside(
    session: Session,
    lead_id: int,
    *,
    now: datetime,
    decided_by: str = "desk",
    draft_id: int | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> None:
    """The owner dealt with the lead (of `workspace_id`) another way (a call, in person). Nothing
    is sent; any pending draft becomes `handled_outside` and a draft scheduled but not yet written
    is cancelled. With `draft_id`, raises `DraftNotPending` unless that draft of this lead is still
    pending."""
    try:
        lead = _locked_lead(session, lead_id, workspace_id)
        if draft_id is not None:
            _pending_draft(session, lead, draft_id)
        _close_lead(session, lead, "handled_outside", now, decided_by)
        # Kept even with no draft to close: a late "not delivered" mustn't reopen the lead.
        lead.handled_at = now
        session.commit()
    except Exception:
        session.rollback()
        raise


def _pending_draft(session: Session, lead: Lead, draft_id: int) -> Draft:
    """The lead's draft `draft_id`, read under the lead's lock; `DraftNotPending` unless it is
    still waiting."""
    draft = session.scalars(
        for_workspace(select(Draft), Draft, lead.workspace_id)
        .where(Draft.id == draft_id, Draft.lead_id == lead.id)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if draft is None:
        raise LookupError(f"no draft with id {draft_id} for lead {lead.id}")
    if draft.status != "pending":
        raise DraftNotPending(draft.id, draft.status)
    return draft


def _expire(session: Session, draft: Draft, lead: Lead, now: datetime) -> None:
    """Save the draft as `expired` (its 24-hour window closed) and raise `WindowClosed`."""
    draft.status = "expired"
    draft.decided_at = now
    session.commit()
    raise WindowClosed(lead.last_inbound_at)


def _close_lead(session: Session, lead: Lead, status: str, now: datetime, decided_by: str) -> None:
    """Close the lead's pending drafts with `status` and mark every message so far answered."""
    pending = session.scalars(
        for_workspace(select(Draft), Draft, lead.workspace_id).where(
            Draft.lead_id == lead.id, Draft.status == "pending"
        )
    )
    for draft in pending:
        draft.status = status
        draft.decided_at = now
        draft.decided_by = decided_by
    # Cancels a scheduled draft; a worker drafting right now sees the watermark and discards.
    lead.draft_due_at = None
    latest_inbound = session.scalar(
        for_workspace(select(func.max(Message.id)), Message, lead.workspace_id).where(
            Message.lead_id == lead.id, Message.direction == "in"
        )
    )
    _resolve(lead, latest_inbound)


def _resolve(lead: Lead, message_id: int | None) -> None:
    """Advance the lead's answered-up-to watermark; it never moves backwards."""
    if message_id is None:
        return
    if lead.resolved_up_to_message_id is None or message_id > lead.resolved_up_to_message_id:
        lead.resolved_up_to_message_id = message_id


def _locked_lead(session: Session, lead_id: int, workspace_id: int) -> Lead:
    """Lock the lead for the rest of the transaction and read it afresh.

    SQLite ignores `FOR UPDATE`, so a no-op write takes the lock first: SQLite's write lock
    (a second action waits for this one to commit, then reads what it did) and the row lock on
    Postgres. Without it, two Sends could both see the draft pending and both reach the channel.
    """
    session.execute(
        for_workspace(update(Lead), Lead, workspace_id)
        .where(Lead.id == lead_id)
        .values(id=Lead.id)
        .execution_options(synchronize_session=False)
    )
    lead = session.scalar(
        for_workspace(select(Lead), Lead, workspace_id)
        .where(Lead.id == lead_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if lead is None:
        raise LookupError(f"no lead with id {lead_id}")
    return lead
