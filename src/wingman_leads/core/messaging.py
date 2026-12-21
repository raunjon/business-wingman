"""The one front door for lead messages, whatever channel they arrive on.

Inbound messages are deduplicated by the channel's message id, a burst is answered once
(`draft_due_at` is pushed back on every message and persisted, so a restart keeps it), and a new
message supersedes any draft still waiting for the owner, so an outdated reply can't be approved.

Every outbound message goes through `send_text`, which refuses free text outside the 24-hour
window after the lead's last message. Nothing else may call a channel's `send_text`.

A business's own system can also send to its leads without Wingman (a template, a flow, a person
in its own chat). `record_outbound` stores such a message on the lead and treats it like the
owner replying, so Wingman never drafts an answer to something already answered.
"""

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from wingman_leads.channels.base import Channel, ChannelError, SendContext
from wingman_leads.core.reply_wait import stored_seconds
from wingman_leads.db.models import Draft, Lead, Message

log = logging.getLogger(__name__)

# Free text may only be sent this long after the lead's last message; after that, only templates.
REPLY_WINDOW = timedelta(hours=24)


@dataclass(frozen=True)
class InboundResult:
    """A message stored (or found already stored, `duplicate`): its lead and its own id."""

    lead_id: int
    message_id: int
    duplicate: bool


class WindowClosed(Exception):
    """Free text can't be sent: the lead's last message is more than 24 hours old (or none)."""

    def __init__(self, last_inbound_at: datetime | None):
        self.last_inbound_at = last_inbound_at
        if last_inbound_at is None:
            reason = "This lead has never written, so a free-text reply can't be sent."
        else:
            reason = (
                "The lead's last message is more than 24 hours old, so a free-text reply can't "
                "be sent; only an approved template can reach them now."
            )
        super().__init__(reason)


class MessagingCore:
    def __init__(self, channels: dict[str, Channel], debounce_seconds_fn: Callable[[], int]):
        self.channels = channels
        # A function, so a knowledge reload changes the debounce without a restart.
        self._debounce_seconds = debounce_seconds_fn

    def receive_inbound(
        self,
        session: Session,
        *,
        channel: str,
        external_lead_id: str,
        external_message_id: str,
        kind: Literal["text", "other"],
        body: str | None,
        received_at: datetime,
        display_name: str | None = None,
        source: str = "live",
    ) -> InboundResult:
        """Store one inbound message and schedule a reply. Flushes; the caller commits.

        A message whose `(channel, external_message_id)` is already stored changes nothing.
        `kind="other"` (an image, a voice note) is stored without needing a body; the worker
        routes it to a human. `source` marks a lead created here (and so its messages), e.g.
        "simulator"; an existing lead keeps its own.
        """
        if channel not in self.channels:
            raise ValueError(f"unknown channel '{channel}'")
        if kind == "text" and not body:
            raise ValueError("a text message needs a body")

        # Lock the lead first: concurrent deliveries for one lead, and the worker publishing a
        # draft for it, take turns, so the duplicate check below can't race.
        lead = self._lock_or_create_lead(session, channel, external_lead_id, display_name, source)

        existing = _stored(session, channel, external_message_id)
        if existing is not None:
            return existing

        message = Message(
            lead_id=lead.id,
            channel=channel,
            external_id=external_message_id,
            direction="in",
            kind=kind,
            body=body,
            sender="lead",
            source=lead.source,
            created_at=received_at,
        )
        session.add(message)

        # A message delivered late (a channel retry) must not pull the times or the name backwards.
        if lead.last_inbound_at is None or received_at >= lead.last_inbound_at:
            lead.last_inbound_at = received_at
            if display_name:
                lead.display_name = display_name
        if _answered_already(session, lead, received_at):
            # Delivered late, after the business's system reported a reply sent after it (and
            # after every other unanswered message): already answered, so nothing is drafted.
            session.flush()
            lead.resolved_up_to_message_id = message.id
            lead.draft_due_at = None
        else:
            # The owner's choice on the Settings page, else settings.yaml's debounce_seconds.
            wait = stored_seconds(session)
            if wait is None:
                wait = self._debounce_seconds()
            due = received_at + timedelta(seconds=wait)
            if lead.draft_due_at is None or due > lead.draft_due_at:
                lead.draft_due_at = due

        pending = session.scalars(
            select(Draft).where(Draft.lead_id == lead.id, Draft.status == "pending")
        )
        for draft in pending:
            draft.status = "superseded"
            draft.decided_at = received_at
        session.flush()
        return InboundResult(lead_id=lead.id, message_id=message.id, duplicate=False)

    def record_outbound(
        self,
        session: Session,
        *,
        channel: str,
        external_lead_id: str,
        external_message_id: str,
        text: str,
        sent_at: datetime,
        template: str | None = None,
        display_name: str | None = None,
        source: str = "live",
    ) -> InboundResult:
        """Store a message the business's own system sent to a lead itself. Flushes; the caller
        commits.

        It counts as the owner replying to everything the lead wrote up to `sent_at`: a waiting
        draft becomes `replied_by_owner`, those messages count as answered, and a draft not yet
        written is cancelled unless the lead wrote again after it. It never opens or extends the
        24-hour window, and nothing is sent. A message whose `(channel, external_message_id)`
        is already stored changes nothing. An unknown lead is created, with no draft scheduled.
        """
        if channel not in self.channels:
            raise ValueError(f"unknown channel '{channel}'")
        if not text.strip():
            raise ValueError("an outbound message needs its text")

        lead = self._lock_or_create_lead(session, channel, external_lead_id, display_name, source)
        existing = _stored(session, channel, external_message_id)
        if existing is not None:
            return existing
        if display_name and not lead.display_name:
            lead.display_name = display_name

        message = Message(
            lead_id=lead.id,
            channel=channel,
            external_id=external_message_id,
            direction="out",
            kind="text",
            body=text,
            template=template,
            sender="api",
            source=lead.source,
            created_at=sent_at,
        )
        session.add(message)

        # The watermark goes by message id ("every inbound id up to here is answered"), but ids
        # follow arrival, not sending: a message sent after this one can have arrived first, with
        # a lower id. So stop just below the first unanswered message the lead sent after this
        # one (one already answered, below the watermark, needs nothing and blocks nothing).
        watermark = lead.resolved_up_to_message_id
        first_after = session.scalar(
            select(func.min(Message.id)).where(
                Message.lead_id == lead.id,
                Message.direction == "in",
                Message.created_at > sent_at,
                *([Message.id > watermark] if watermark is not None else []),
            )
        )
        answered = session.scalar(
            select(func.max(Message.id)).where(
                Message.lead_id == lead.id,
                Message.direction == "in",
                Message.created_at <= sent_at,
                *([Message.id < first_after] if first_after is not None else []),
            )
        )
        # A pending draft covers the lead's newest message; if that came after this one, the
        # draft answers something the system didn't, so it stays. One that covers no message at
        # all (a "not delivered" draft for a lead who never wrote) is replaced by this reply.
        pending = session.scalars(
            select(Draft).where(
                Draft.lead_id == lead.id,
                Draft.status == "pending",
                Draft.covers_up_to_message_id <= (answered or 0),
            )
        )
        for draft in pending:
            draft.status = "replied_by_owner"
            draft.decided_at = sent_at
        if answered is not None and (
            lead.resolved_up_to_message_id is None or answered > lead.resolved_up_to_message_id
        ):
            lead.resolved_up_to_message_id = answered
        if first_after is None:
            # Cancels a scheduled draft; a worker drafting right now sees the watermark and
            # discards what it wrote.
            lead.draft_due_at = None
        session.flush()
        return InboundResult(lead_id=lead.id, message_id=message.id, duplicate=False)

    def send_text(
        self,
        session: Session,
        *,
        lead_id: int,
        text: str,
        sender: Literal["assistant", "owner", "api"],
        now: datetime,
        draft_id: int | None = None,
    ) -> int:
        """Send free text to a lead and store it; return the stored message's id.

        Raises `WindowClosed` (and sends nothing) outside the 24-hour window. The channel is
        called before anything is stored, so a channel error leaves no outbound row. Flushes;
        the caller commits.
        """
        if not text.strip():
            raise ValueError("text to send is empty")
        # Same lock as `receive_inbound`, so the window is judged on the lead's latest message.
        lead = session.scalar(
            select(Lead)
            .where(Lead.id == lead_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if lead is None:
            raise LookupError(f"no lead with id {lead_id}")
        if not self.window_open(lead, now):
            raise WindowClosed(lead.last_inbound_at)
        channel = self.channels.get(lead.channel)
        if channel is None:
            raise ValueError(f"unknown channel '{lead.channel}'")

        if getattr(channel, "wants_context", False):
            context = SendContext(
                lead_id=lead.id,
                draft_id=draft_id,
                idempotency_key=_idempotency_key(session, lead.id, draft_id, text),
            )
            external_id = channel.send_text(lead.external_id, text, context=context)
        else:
            external_id = channel.send_text(lead.external_id, text)

        # A channel that honours an idempotency key answers a repeat with the id it gave the
        # first time: that reply is already stored, so this send changes nothing.
        already = session.execute(
            select(Message.id, Message.lead_id, Message.direction, Message.delivery_status).where(
                Message.channel == lead.channel, Message.external_id == external_id
            )
        ).first()
        if already is not None:
            if already.lead_id != lead.id or already.direction != "out":
                log.warning("%s answered a message id already used elsewhere", lead.channel)
                raise ChannelError("relay_unclear" if lead.channel == "relay" else "unclear")
            if already.delivery_status == "failed":
                # The system answered with a reply it already reported failed: nothing new went
                # out, so this is no success (the lead stays waiting).
                log.warning("%s answered a reply already reported failed", lead.channel)
                raise ChannelError("relay_unclear" if lead.channel == "relay" else "unclear")
            return already.id
        message = Message(
            lead_id=lead.id,
            channel=lead.channel,
            external_id=external_id,
            direction="out",
            kind="text",
            body=text,
            sender=sender,
            draft_id=draft_id,
            source=lead.source,
            created_at=now,
            # A channel that reports delivery (the Cloud API) moves this on later; one that
            # can't (the simulator) has nothing more to say, so its messages count as delivered.
            delivery_status="sent" if getattr(channel, "reports_delivery", False) else "delivered",
            delivery_status_at=now,
        )
        session.add(message)
        session.flush()
        return message.id

    @staticmethod
    def window_open(lead: Lead, now: datetime) -> bool:
        """Whether free text may be sent to `lead` at `now`."""
        return lead.last_inbound_at is not None and now - lead.last_inbound_at <= REPLY_WINDOW

    def _lock_or_create_lead(
        self,
        session: Session,
        channel: str,
        external_id: str,
        display_name: str | None,
        source: str,
    ) -> Lead:
        lead = self._locked_lead(session, channel, external_id)
        if lead is None:
            try:
                with session.begin_nested():
                    lead = Lead(
                        channel=channel,
                        external_id=external_id,
                        display_name=display_name,
                        source=source,
                    )
                    session.add(lead)
            except IntegrityError:
                # Another delivery created this lead first; take its row (and its lock).
                lead = self._locked_lead(session, channel, external_id)
                if lead is None:
                    raise
        return lead

    @staticmethod
    def _locked_lead(session: Session, channel: str, external_id: str) -> Lead | None:
        return session.scalar(
            select(Lead)
            .where(Lead.channel == channel, Lead.external_id == external_id)
            .with_for_update()
            # The session may hold an older copy of this lead; read the locked row afresh.
            .execution_options(populate_existing=True)
        )


def _stored(session: Session, channel: str, external_message_id: str) -> InboundResult | None:
    """The message already stored under this channel id, as a duplicate, or None."""
    row = session.execute(
        select(Message.id, Message.lead_id).where(
            Message.channel == channel, Message.external_id == external_message_id
        )
    ).first()
    if row is None:
        return None
    return InboundResult(lead_id=row.lead_id, message_id=row.id, duplicate=True)


def _answered_already(session: Session, lead: Lead, received_at: datetime) -> bool:
    """Whether a reply the business's system reported (`record_outbound`) was sent at or after
    `received_at` and after every message of the lead still unanswered. Only those count: their
    sender saw the lead's messages first, while Wingman's own replies were written without a
    message that hadn't arrived yet."""
    # A failed reply put the lead back in the waiting list (`needs_answer_again`) without moving
    # its watermark, so what it answered only looks answered. Until a reply sent after it gets
    # through, or the owner marks the lead handled, nothing late is resolved. Read from the
    # messages, not the waiting draft: a late message supersedes that draft.
    failed = session.execute(
        select(Message.id, Message.created_at)
        .where(
            Message.lead_id == lead.id,
            Message.direction == "out",
            Message.delivery_status == "failed",
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(1)
    ).first()
    if failed is not None and not (
        lead.handled_at is not None and lead.handled_at >= failed.created_at
    ):
        # Later as `needs_answer_again` counts it: by send time, the id breaking a tie.
        answered_since = session.scalar(
            select(
                exists().where(
                    Message.lead_id == lead.id,
                    Message.direction == "out",
                    or_(
                        Message.created_at > failed.created_at,
                        and_(Message.created_at == failed.created_at, Message.id > failed.id),
                    ),
                    or_(Message.delivery_status.is_(None), Message.delivery_status != "failed"),
                )
            )
        )
        if not answered_since:
            return False
    # A reply reported failed never reached the lead, so it answers nothing.
    replied_at = session.scalar(
        select(func.max(Message.created_at)).where(
            Message.lead_id == lead.id,
            Message.direction == "out",
            Message.sender == "api",
            or_(Message.delivery_status.is_(None), Message.delivery_status != "failed"),
        )
    )
    if replied_at is None or received_at > replied_at:
        return False
    unanswered = select(func.max(Message.created_at)).where(
        Message.lead_id == lead.id, Message.direction == "in"
    )
    if lead.resolved_up_to_message_id is not None:
        unanswered = unanswered.where(Message.id > lead.resolved_up_to_message_id)
    newest = session.scalar(unanswered)
    return newest is None or newest <= replied_at


def _idempotency_key(session: Session, lead_id: int, draft_id: int | None, text: str) -> str:
    """The same for a retry of the same reply: same lead, same newest lead message (the reply
    answers the same thing), same draft and same text. An edit or a new lead message changes it,
    and so does a reply to this lead reported failed: sending again after a failure is a new
    attempt, not a repeat of the one that failed."""
    latest_inbound = session.scalar(
        select(func.max(Message.id)).where(Message.lead_id == lead_id, Message.direction == "in")
    )
    failed = session.scalar(
        select(func.count())
        .select_from(Message)
        .where(
            Message.lead_id == lead_id,
            Message.direction == "out",
            Message.delivery_status == "failed",
        )
    )
    seed = f"{lead_id}:{latest_inbound or 0}:{draft_id or ''}:{failed}:{text}"
    return hashlib.sha256(seed.encode()).hexdigest()[:40]
