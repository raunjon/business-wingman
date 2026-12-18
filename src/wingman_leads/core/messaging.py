"""The one front door for lead messages, whatever channel they arrive on.

Inbound messages are deduplicated by the channel's message id, a burst is answered once
(`draft_due_at` is pushed back on every message and persisted, so a restart keeps it), and a new
message supersedes any draft still waiting for the owner, so an outdated reply can't be approved.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from wingman_leads.channels.base import Channel
from wingman_leads.db.models import Draft, Lead, Message


@dataclass(frozen=True)
class InboundResult:
    lead_id: int
    message_id: int | None
    duplicate: bool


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
    ) -> InboundResult:
        """Store one inbound message and schedule a reply. Flushes; the caller commits.

        A message whose `(channel, external_message_id)` is already stored changes nothing.
        `kind="other"` (an image, a voice note) is stored without needing a body; the worker
        routes it to a human.
        """
        if channel not in self.channels:
            raise ValueError(f"unknown channel '{channel}'")
        if kind == "text" and not body:
            raise ValueError("a text message needs a body")

        # Lock the lead first: concurrent deliveries for one lead, and the worker publishing a
        # draft for it, take turns, so the duplicate check below can't race.
        lead = self._lock_or_create_lead(session, channel, external_lead_id, display_name)

        existing = session.scalar(
            select(Message.id).where(
                Message.channel == channel, Message.external_id == external_message_id
            )
        )
        if existing is not None:
            return InboundResult(lead_id=lead.id, message_id=None, duplicate=True)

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
        due = received_at + timedelta(seconds=self._debounce_seconds())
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

    def _lock_or_create_lead(
        self, session: Session, channel: str, external_id: str, display_name: str | None
    ) -> Lead:
        lead = self._locked_lead(session, channel, external_id)
        if lead is None:
            try:
                with session.begin_nested():
                    lead = Lead(channel=channel, external_id=external_id, display_name=display_name)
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
