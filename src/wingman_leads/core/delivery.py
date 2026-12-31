"""Delivery statuses for outbound messages, as a channel reports them after the send.

A status only moves forward (sent → delivered → read); `failed` always wins and is final. A
reply that failed doesn't count as an answer: unless the lead was answered or handled since,
it goes back in the owner's waiting list and the owner gets one alert.

A report can arrive before its message is stored (the channel answers the send, and the status
webhook can race the sending transaction's commit). Such a report waits in `delivery_reports`
and the worker applies it once the message exists.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session

from wingman_leads.assistant.prompt import PROMPT_VERSION
from wingman_leads.channels.whatsapp_cloud import delivery_failure
from wingman_leads.core.events import emit, message_data
from wingman_leads.db.models import DeliveryReport, Draft, Lead, Message, Workspace
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.notify.base import NOTIFY_TITLE, Notifier

log = logging.getLogger(__name__)

# The held draft's reason, beside "non-text message" and "drafting failed".
NOT_DELIVERED = "reply not delivered"
# A send commits within seconds; a report still unclaimed after this is for a message Wingman
# never sent (one sent from the WhatsApp app or another tool).
REPORT_TTL = timedelta(hours=1)
_ORDER = {"sent": 1, "delivered": 2, "read": 3}
_MAX_ERROR_CHARS = 500


@dataclass(frozen=True)
class Failure:
    """A reply that just failed and reopened its lead: the owner's alert, once committed."""

    lead_id: int
    lead_name: str


def record_status(
    session: Session,
    *,
    channel: str,
    external_message_id: str,
    status: str,
    at: datetime,
    received_at: datetime,
    error_code: int | None = None,
    error: str | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> Message | None:
    """Apply one status report from a channel of `workspace_id`. Return the message if this
    report is what made it fail (so the caller acts on it once); otherwise None. Unknown statuses
    change nothing; a report for a message the workspace hasn't stored yet waits (see
    `apply_waiting_reports`).

    One conditional UPDATE decides, so two reports for the same message arriving at once can't
    both act on the state they read: the database applies them one after the other, and the
    second sees what the first wrote. Flushes; the caller commits."""
    if status == "failed":
        values = dict(
            delivery_status="failed",
            delivery_status_at=at,
            delivery_error_code=error_code,
            delivery_error=error[:_MAX_ERROR_CHARS] if error else None,
        )
        # Anything not yet failed may fail (a NULL status counts too).
        allowed = or_(Message.delivery_status.is_(None), Message.delivery_status != "failed")
    elif status in _ORDER:
        values = dict(delivery_status=status, delivery_status_at=at)
        earlier = [s for s, rank in _ORDER.items() if rank < _ORDER[status]]
        allowed = or_(Message.delivery_status.is_(None), Message.delivery_status.in_(earlier))
    else:
        return None
    session.flush()
    same_message = (
        Message.channel == channel,
        Message.external_id == external_message_id,
        Message.direction == "out",
    )
    # Twice at most: the message can commit between the UPDATE and the check that it exists.
    for _ in range(2):
        changed = session.execute(
            for_workspace(update(Message), Message, workspace_id)
            .where(*same_message, allowed)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount == 1:
            session.expire_all()
            message = session.scalars(
                for_workspace(select(Message), Message, workspace_id).where(*same_message)
            ).one()
            emit(
                session,
                "message.status_changed",
                message.lead,
                {
                    "message": message_data(message),
                    "status": status,
                    "error_code": error_code,
                    "error": message.delivery_error,
                    "at": at.isoformat(),
                },
                at,
            )
            return message if status == "failed" else None
        if session.scalar(
            select(for_workspace(exists(), Message, workspace_id).where(*same_message))
        ):
            continue
        session.add(
            DeliveryReport(
                workspace_id=workspace_id,
                channel=channel,
                external_message_id=external_message_id,
                status=status,
                at=at,
                error_code=error_code,
                error=error[:_MAX_ERROR_CHARS] if error else None,
                received_at=received_at,
            )
        )
        session.flush()
        return None
    return None  # it exists and this report is no step forward


def workspaces_with_reports(session: Session) -> list[int]:
    """The workspaces with a report waiting: a query about no single workspace. A suspended one's
    wait until it is resumed."""
    table = DeliveryReport.__table__
    waiting = select(table.c.workspace_id)
    return list(
        session.scalars(
            select(Workspace.id)
            .where(Workspace.id.in_(waiting), Workspace.status != "suspended")
            .order_by(Workspace.id)
        )
    )


def apply_waiting_reports(
    session: Session,
    *,
    now: datetime,
    knowledge_version: str,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> list[Failure]:
    """Apply the workspace's waiting reports whose message is stored now, oldest first, and
    drop those nobody claimed within REPORT_TTL. Returns the failures that reopened a lead.
    Flushes."""
    claimed = session.scalars(
        for_workspace(select(DeliveryReport), DeliveryReport, workspace_id)
        .where(
            for_workspace(exists(), Message, workspace_id).where(
                Message.channel == DeliveryReport.channel,
                Message.external_id == DeliveryReport.external_message_id,
                Message.direction == "out",
            )
        )
        .order_by(DeliveryReport.at, DeliveryReport.id)
    ).all()
    failures: list[Failure] = []
    for report in claimed:
        failed = record_status(
            session,
            channel=report.channel,
            external_message_id=report.external_message_id,
            status=report.status,
            at=report.at,
            received_at=report.received_at,
            error_code=report.error_code,
            error=report.error,
            workspace_id=workspace_id,
        )
        session.delete(report)
        if failed is not None:
            failure = handle_failure(session, failed, now=now, knowledge_version=knowledge_version)
            if failure is not None:
                failures.append(failure)
    session.execute(
        for_workspace(delete(DeliveryReport), DeliveryReport, workspace_id).where(
            DeliveryReport.received_at < now - REPORT_TTL
        )
    )
    session.flush()
    return failures


def handle_failure(
    session: Session, message: Message, *, now: datetime, knowledge_version: str
) -> Failure | None:
    """Reopen the lead of a reply that just failed. None if it was answered or handled since."""
    draft = needs_answer_again(
        session,
        message,
        delivery_failure(message.delivery_error_code),
        now=now,
        knowledge_version=knowledge_version,
    )
    if draft is None:
        return None
    return Failure(message.lead_id, message.lead.display_name or "a lead")


def alert(notifier: Notifier, base_url: str, failures: list[Failure]) -> None:
    """Tell the owner about each failure. Call after the commit; never raises."""
    base = base_url.rstrip("/")
    for failure in failures:
        try:
            notifier.notify(
                NOTIFY_TITLE,
                f"Your reply to {failure.lead_name} wasn't delivered; it needs answering again.",
                f"{base}/leads/{failure.lead_id}",
            )
        except Exception as error:
            log.warning("not-delivered alert not sent (%s)", type(error).__name__)


def needs_answer_again(
    session: Session, message: Message, reason: str, *, now: datetime, knowledge_version: str
) -> Draft | None:
    """Put the lead of a failed reply back in the waiting list, saying why.

    A draft already waiting for the lead carries the warning; otherwise a held draft with no
    reply is created, so the owner writes again rather than re-sending what failed. Nothing is
    reopened (None) if a later reply to the lead hasn't failed, or the owner marked the lead
    handled outside the chat since. Flushes.
    """
    lead = message.lead
    session.flush()
    # Serialised with the worker publishing a draft and with the owner's actions for this lead
    # (they take the same lock), so each sees what the other committed.
    session.execute(
        for_workspace(update(Lead), Lead, message.workspace_id)
        .where(Lead.id == lead.id)
        .values(draft_claimed_at=Lead.draft_claimed_at)
        .execution_options(synchronize_session=False)
    )
    session.refresh(lead)
    # Later by send time, not by id: the business's system may record an older reply after
    # this one (`record_outbound`). The id only breaks a tie between equal times.
    answered_since = session.scalar(
        select(
            for_workspace(exists(), Message, message.workspace_id).where(
                Message.lead_id == lead.id,
                Message.direction == "out",
                or_(
                    Message.created_at > message.created_at,
                    and_(Message.created_at == message.created_at, Message.id > message.id),
                ),
                or_(Message.delivery_status.is_(None), Message.delivery_status != "failed"),
            )
        )
    )
    handled_since = lead.handled_at is not None and lead.handled_at >= message.created_at
    if answered_since or handled_since:
        return None
    warning = f"Your reply didn't reach {lead.display_name or 'the lead'}. {reason}"
    draft = session.scalar(
        for_workspace(select(Draft), Draft, message.workspace_id)
        .where(Draft.lead_id == lead.id, Draft.status == "pending")
        .execution_options(populate_existing=True)
        .order_by(Draft.id.desc())
        .limit(1)
    )
    if draft is None:
        latest_inbound = session.scalar(
            for_workspace(select(func.max(Message.id)), Message, message.workspace_id).where(
                Message.lead_id == lead.id, Message.direction == "in"
            )
        )
        draft = Draft(
            workspace_id=message.workspace_id,
            lead_id=lead.id,
            reply="",
            needs_human=True,
            needs_human_reason=NOT_DELIVERED,
            # "none": no model wrote this; it only holds the lead for the owner.
            model="none",
            prompt_version=PROMPT_VERSION,
            knowledge_version=knowledge_version,
            covers_up_to_message_id=latest_inbound or 0,
            created_at=now,
        )
        session.add(draft)
    draft.send_error = warning
    session.flush()
    return draft
