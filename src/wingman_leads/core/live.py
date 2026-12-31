"""What an open Desk needs to keep up without a reload (BW-52).

A page remembers a `Cursor` of the workspace it shows: the newest message and draft ids, and tallies
that move whenever something changes in place (a delivery tick, a draft dealt with, a chat
resolved, marked handled or read). Polling compares the stored cursor with `cursor()`, one
query; only when they differ does it look for what changed. A change in another workspace moves
nothing in it, and a cursor of one workspace never equals another's (BW-124).

The tallies count changes rather than compare times: a channel's report carries its own event
time, which can be older than one already stored, or equal to it.
"""

from dataclasses import astuple, dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, select, type_coerce, update
from sqlalchemy.orm import Session

from wingman_leads.db.base import UTCDateTime
from wingman_leads.db.models import (
    ClaudeAccount,
    Draft,
    IntegrationSetting,
    KnowledgeDraft,
    KnowledgePull,
    Lead,
    LeadConversion,
    LeadEvent,
    LeadOffering,
    LeadOutcome,
    LeadStage,
    Message,
    SentOfferings,
    SettingsChange,
    SetupProposal,
    TemplateDraft,
    TemplateSend,
)
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace

# A message's delivery status only moves forward (and `failed` only once), so the sum of these
# ranks over every message grows with each status change.
_STATUS_RANK = {"sent": 1, "delivered": 2, "read": 3, "failed": 4}


@dataclass(frozen=True)
class Cursor:
    # The newest message and draft ids.
    message_id: int = 0
    draft_id: int = 0
    # Sum of every message's delivery-status rank: grows with each tick.
    deliveries: int = 0
    # Drafts no longer pending: grows as each is sent, superseded or marked handled.
    decided: int = 0
    # Sum of every chat's resolved-up-to and seen-up-to ids; neither moves backwards.
    resolved: int = 0
    seen: int = 0
    # The latest "handled outside the chat", as microseconds since the epoch (the server's own
    # clock).
    handled_at: int = 0
    # The newest setup proposal (BW-68): a run that finishes wakes an open Setup page.
    setup_id: int = 0
    # Sum of every template draft's revision (BW-69): grows with each draft made or changed.
    drafts: int = 0
    # The newest lead-offering link (BW-74): a lead moved or a suggestion confirmed.
    offerings: int = 0
    # Sum of every lead's interest revision (BW-76): grows when a level or its reasons change.
    interest: int = 0
    # The newest stage move plus the newest lead event, outcome and conversion (BW-78, BW-80,
    # BW-82): grows when a payment, a cancellation or a signal moves a lead, or an event,
    # outcome or conversion is recorded.
    path: int = 0
    # Sum of every template send's revision (BW-81): grows when a proposal is made, sent,
    # dismissed or superseded, or a send fails, which moves no message or stage.
    template_sends: int = 0
    # The knowledge draft's last change (BW-113), as microseconds since the epoch; 0 with no
    # draft. A save, restore, rebase or discard wakes an open Knowledge page.
    knowledge_draft: int = 0
    # The knowledge pull requests' last change (BW-115), the same way: publishing, and GitHub
    # reporting a PR merged or closed, redraw the Draft panel.
    knowledge_pull: int = 0
    # When your system last set where replies and events go (BW-129), the same way.
    integration: int = 0
    # When offerings were last sent over the API (BW-130), the same way; 0 with none kept. A
    # list sent or forgotten redraws the Settings and Knowledge pages.
    sent_offerings: int = 0
    # The newest change to the workspace's own settings (BW-120), set or cleared.
    workspace_settings: int = 0
    # The Claude account's marks (BW-125): grows when its budget is reached, or its own key is
    # refused or taken again, which the Settings page says.
    claude_account: int = 0
    # Whose cursor it is (BW-124).
    workspace_id: int = DEFAULT_WORKSPACE_ID

    def encode(self) -> str:
        return ".".join(str(part) for part in astuple(self))

    @classmethod
    def decode(cls, text: str | None) -> "Cursor | None":
        """None for a missing or garbled cursor, which counts as "changed"."""
        try:
            parts = [int(p) for p in (text or "").split(".")]
        except ValueError:
            return None
        return cls(*parts) if len(parts) == len(astuple(cls())) else None


def cursor(session: Session, workspace_id: int = DEFAULT_WORKSPACE_ID) -> Cursor:
    """The workspace's cursor, in one query."""
    rank = case(*((Message.delivery_status == s, r) for s, r in _STATUS_RANK.items()), else_=0)
    row = session.execute(
        select(
            for_workspace(select(func.max(Message.id)), Message, workspace_id).scalar_subquery(),
            for_workspace(select(func.max(Draft.id)), Draft, workspace_id).scalar_subquery(),
            for_workspace(select(func.sum(rank)), Message, workspace_id).scalar_subquery(),
            for_workspace(select(func.count()), Draft, workspace_id)
            .where(Draft.status != "pending")
            .scalar_subquery(),
            for_workspace(
                select(func.sum(Lead.resolved_up_to_message_id)), Lead, workspace_id
            ).scalar_subquery(),
            for_workspace(
                select(func.sum(Lead.owner_seen_up_to_message_id)), Lead, workspace_id
            ).scalar_subquery(),
            type_coerce(
                for_workspace(
                    select(func.max(Lead.handled_at)), Lead, workspace_id
                ).scalar_subquery(),
                UTCDateTime,
            ),
            for_workspace(
                select(func.max(SetupProposal.id)), SetupProposal, workspace_id
            ).scalar_subquery(),
            for_workspace(
                select(func.sum(TemplateDraft.revision)), TemplateDraft, workspace_id
            ).scalar_subquery(),
            for_workspace(
                select(func.max(LeadOffering.id)), LeadOffering, workspace_id
            ).scalar_subquery(),
            for_workspace(
                select(func.sum(Lead.interest_revision)), Lead, workspace_id
            ).scalar_subquery(),
            for_workspace(
                select(func.max(LeadStage.id)), LeadStage, workspace_id
            ).scalar_subquery(),
            for_workspace(
                select(func.max(LeadEvent.id)), LeadEvent, workspace_id
            ).scalar_subquery(),
            for_workspace(
                select(func.max(LeadOutcome.id)), LeadOutcome, workspace_id
            ).scalar_subquery(),
            for_workspace(
                select(func.max(LeadConversion.id)), LeadConversion, workspace_id
            ).scalar_subquery(),
            for_workspace(
                select(func.sum(TemplateSend.revision)), TemplateSend, workspace_id
            ).scalar_subquery(),
            type_coerce(
                for_workspace(
                    select(func.max(KnowledgeDraft.updated_at)),
                    KnowledgeDraft,
                    workspace_id,
                ).scalar_subquery(),
                UTCDateTime,
            ),
            type_coerce(
                for_workspace(
                    select(func.max(KnowledgePull.updated_at)),
                    KnowledgePull,
                    workspace_id,
                ).scalar_subquery(),
                UTCDateTime,
            ),
            type_coerce(
                for_workspace(
                    select(func.max(IntegrationSetting.updated_at)),
                    IntegrationSetting,
                    workspace_id,
                ).scalar_subquery(),
                UTCDateTime,
            ),
            type_coerce(
                for_workspace(
                    select(func.max(SentOfferings.sent_at)), SentOfferings, workspace_id
                ).scalar_subquery(),
                UTCDateTime,
            ),
            for_workspace(select(func.max(SettingsChange.id)), SettingsChange, workspace_id)
            .where(SettingsChange.setting == "workspace")
            .scalar_subquery(),
            for_workspace(
                select(func.max(ClaudeAccount.revision)), ClaudeAccount, workspace_id
            ).scalar_subquery(),
        )
    ).one()
    (
        *numbers,
        handled,
        setup,
        drafts,
        offerings,
        interest,
        stage,
        event,
        outcome,
        converted,
        sends,
        knowledge_draft,
        knowledge_pull,
        integration,
        sent_offerings,
        workspace_settings,
        claude_account,
    ) = row
    return Cursor(
        *(int(n or 0) for n in numbers),
        _micros(handled),
        int(setup or 0),
        int(drafts or 0),
        int(offerings or 0),
        int(interest or 0),
        int(stage or 0) + int(event or 0) + int(outcome or 0) + int(converted or 0),
        int(sends or 0),
        _micros(knowledge_draft),
        _micros(knowledge_pull),
        _micros(integration),
        _micros(sent_offerings),
        int(workspace_settings or 0),
        int(claude_account or 0),
        workspace_id,
    )


def mark_seen(session: Session, lead_id: int, workspace_id: int = DEFAULT_WORKSPACE_ID) -> None:
    """The owner has seen every message in this chat so far. Never moves backwards."""
    newest = (
        for_workspace(select(func.max(Message.id)), Message, workspace_id)
        .where(Message.lead_id == lead_id)
        .scalar_subquery()
    )
    session.execute(
        for_workspace(update(Lead), Lead, workspace_id)
        .where(Lead.id == lead_id)
        .where(func.coalesce(Lead.owner_seen_up_to_message_id, 0) < newest)
        .values(owner_seen_up_to_message_id=newest)
    )


def messages_after(
    session: Session, lead_id: int, after: int, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> list[Message]:
    """The lead's messages newer than `after`, oldest first."""
    return list(
        session.scalars(
            for_workspace(select(Message), Message, workspace_id)
            .where(Message.lead_id == lead_id, Message.id > after)
            .order_by(Message.id)
        )
    )


def delivered(
    session: Session,
    lead_id: int,
    first: int,
    last: int,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> list[Message]:
    """Messages the page shows (`first <= id <= last`) that have a delivery status: what to
    redraw when the deliveries tally moved, since the tally can't say which."""
    return list(
        session.scalars(
            for_workspace(select(Message), Message, workspace_id)
            .where(
                Message.lead_id == lead_id,
                Message.id.between(first, last),
                Message.delivery_status.is_not(None),
            )
            .order_by(Message.id)
        )
    )


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _micros(at: datetime | None) -> int:
    return (at - _EPOCH) // timedelta(microseconds=1) if at is not None else 0
