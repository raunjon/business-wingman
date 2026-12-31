"""What Wingman remembers: leads, their messages, drafted replies, per-category modes and the
drafting model chosen on the Settings page."""

import secrets
from datetime import date, datetime
from typing import Any, Literal, get_args

from sqlalchemy import (
    JSON,
    Date,
    Enum,
    Float,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from wingman_leads.assistant.models import Effort
from wingman_leads.db.base import Base, UTCDateTime, utcnow
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID

Direction = Literal["in", "out"]
MessageKind = Literal["text", "other"]
Sender = Literal["lead", "assistant", "owner", "api"]
DraftStatus = Literal[
    "pending",
    "sent",
    "sent_edited",
    "auto_sent",
    "replied_by_owner",
    "handled_outside",
    "superseded",
    "expired",
]
CategoryMode = Literal["approval", "auto"]
EventStatus = Literal["pending", "delivered", "dead"]
# How far an outbound message got, as the channel reports it. Only moves forward, except that
# `failed` always wins.
DeliveryStatus = Literal["sent", "delivered", "read", "failed"]
# How interested a lead looks (BW-76); the same levels as rules.yaml.
InterestLevel = Literal["warm", "cool", "cold"]
# How a call or other step a person does went (BW-80).
Outcome = Literal["converted", "maybe", "not_interested", "no_answer"]
# Where an outcome was recorded: on the Desk, or through the messaging API.
OutcomeSource = Literal["desk", "api"]
# How a conversion was found (BW-82): Wingman sent the confirmation template, the business's
# system reported sending it, or someone marked the lead converted (on the Desk or the API).
ConversionHow = Literal["sent", "reported", "desk", "api"]
# A template Wingman sends (BW-81): proposed by a stage and waiting for the owner, sent (as
# proposed, or with values the owner changed), dismissed, or superseded by a later proposal.
# `unclear`: sent through the API, but WhatsApp's answer never came (it may have reached the
# lead); kept so the same external_send_id sends nothing again.
TemplateSendStatus = Literal[
    "pending", "sent", "sent_edited", "auto_sent", "dismissed", "superseded", "unclear"
]
# Who asked for it: a stage the lead reached, the owner on the Desk, or the messaging API.
TemplateSendSource = Literal["stage", "desk", "api"]
# Where an API key came from (BW-84): created on the Settings page, or WINGMAN_API_KEY in .env.
ApiKeySource = Literal["dashboard", "env"]
# What a Claude call was for (BW-85). Signals and offering suggestions ride on the draft's call.
ClaudePaidBy = Literal["own", "host"]
ClaudeCallKind = Literal["draft", "opening", "setup", "template_draft", "draft_try"]
WorkspaceStatus = Literal["active", "suspended"]


def _choice(literal: Any, name: str) -> Enum:
    """A string column limited to the literal's values: VARCHAR + CHECK, no native enum."""
    return Enum(*get_args(literal), name=name, native_enum=False, create_constraint=True)


def _webhook_token() -> str:
    return secrets.token_urlsafe(32)


def _by(*columns: str) -> Index:
    """An index for one workspace's rows, by `columns` if any: with the workspace first, so a
    query for a workspace's rows by a column never has to choose between two indexes."""
    return Index(None, "workspace_id", *columns)


def _unique(table: str, *columns: str) -> Index:
    """`columns` unique within a workspace; with none, one row a workspace. An index, not a
    constraint: SQLite can drop and make one without rebuilding the table."""
    return Index(
        "_".join(("uq", table, "workspace_id", *columns)), "workspace_id", *columns, unique=True
    )


def _workspace_key() -> Any:
    """`workspace_id` as part of the primary key."""
    return mapped_column(primary_key=True, default=DEFAULT_WORKSPACE_ID, server_default="1")


class InWorkspace:
    """A table whose rows each belong to a workspace. A plain column with no foreign key: adding
    one would make SQLite rebuild every table. Queries go through `db.scope`."""

    workspace_id: Mapped[int] = mapped_column(default=DEFAULT_WORKSPACE_ID, server_default="1")


class Workspace(Base):
    """One business's own leads, knowledge, keys and settings (BW-119). The migration makes the
    default one (id 1, slug "default") and puts every row there was in it."""

    __tablename__ = "workspaces"
    __table_args__ = (Index("uq_workspaces_webhook_token", "webhook_token", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    status: Mapped[WorkspaceStatus] = mapped_column(
        _choice(WorkspaceStatus, "workspace_status"), default="active"
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # Its WhatsApp webhook's path, /webhooks/whatsapp/<token> (BW-123): random, so nobody finds
    # another workspace's by guessing. What proves a delivery is Meta's signature, not this.
    webhook_token: Mapped[str | None] = mapped_column(String(64), default=_webhook_token)


class Lead(InWorkspace, Base):
    """One contact on one channel."""

    __tablename__ = "leads"
    __table_args__ = (
        _unique("leads", "channel", "external_id"),
        _by("draft_due_at"),
        _by("stage_due"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    channel: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str | None] = mapped_column(String(255))
    # Where the lead came from: "live", "simulator", or an import of past chats.
    source: Mapped[str] = mapped_column(String(32), default="live")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_inbound_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    draft_due_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    # Set while one worker pass is drafting for this lead.
    draft_claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # The newest inbound message that has been answered or dealt with. Never moves backwards.
    resolved_up_to_message_id: Mapped[int | None]
    # The last time the owner marked the lead handled outside the chat.
    handled_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # The newest message the owner has seen in this chat: a later inbound one makes it unread.
    # Never moves backwards.
    owner_seen_up_to_message_id: Mapped[int | None]
    # How interested the lead looks (BW-76), as the interest rules last worked it out
    # (`core.interest`): the level, the matching rules' reasons, the rules' version, and when.
    # None until first worked out. Changes of level are kept in `lead_interest`.
    # Plain text, unlike `lead_interest.level`: a CHECK here would make SQLite rebuild `leads`,
    # which the tables pointing at it forbid. Only `core.interest` writes it.
    interest: Mapped[str | None] = mapped_column(String(4))
    interest_reasons: Mapped[list[str] | None] = mapped_column(JSON, default=list)
    interest_rules_version: Mapped[str | None] = mapped_column(String(16))
    interest_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Grows whenever the level or reasons change, so an open Desk redraws them (core/live.py).
    interest_revision: Mapped[int | None] = mapped_column(default=0)
    # Where the lead is on path.yaml (BW-78, core/stages.py): the stage's id (kept when the path
    # drops it), when it entered and why. `stage_due`: something happened that may move it.
    stage: Mapped[str | None] = mapped_column(String(64))
    stage_entered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    stage_reason: Mapped[str | None] = mapped_column(Text)
    stage_due: Mapped[bool | None] = mapped_column(default=False, index=True)
    # When the lead was closed as lost: an outcome of not interested (BW-80). Cleared when a later
    # outcome is anything else.
    lost_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # The newest of the lead's messages already looked at for the confirmation template (BW-82,
    # core/conversions.py): each is judged once, against the offering the lead is on then.
    conversion_checked_up_to: Mapped[int | None] = mapped_column()

    messages: Mapped[list["Message"]] = relationship(
        back_populates="lead", order_by="Message.id", cascade="all, delete-orphan"
    )
    drafts: Mapped[list["Draft"]] = relationship(
        back_populates="lead", order_by="Draft.id", cascade="all, delete-orphan"
    )


class Message(InWorkspace, Base):
    """One message in or out. `external_id` is the channel's own message id, stored once."""

    __tablename__ = "messages"
    # NULLs never collide, so outbound messages without a channel id are not constrained.
    __table_args__ = (
        _unique("messages", "channel", "external_id"),
        _by("lead_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    channel: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str | None] = mapped_column(String(255))
    direction: Mapped[Direction] = mapped_column(_choice(Direction, "direction"))
    kind: Mapped[MessageKind] = mapped_column(_choice(MessageKind, "kind"))
    body: Mapped[str | None] = mapped_column(Text)
    sender: Mapped[Sender] = mapped_column(_choice(Sender, "sender"))
    # A template the business's own system sent (`body` is its rendered text); None otherwise.
    template: Mapped[str | None] = mapped_column(String(255))
    # The tap buttons sent under an outbound reply (BW-94); None for a message without any.
    buttons: Mapped[list[str] | None] = mapped_column(JSON)
    draft_id: Mapped[int | None] = mapped_column(ForeignKey("drafts.id"))
    # The API key that passed this message in (BW-85), so a draft answering it is spend of that
    # key; None for messages from the Cloud API, the simulator or the dashboard. An `api_keys`
    # id, but with no foreign key: adding one would make SQLite rebuild `messages`, which fails
    # while other tables point at its rows. Keys are revoked, never deleted.
    api_key_id: Mapped[int | None]
    source: Mapped[str] = mapped_column(String(32), default="live")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # Outbound only (None for inbound). For `failed`, the channel's error code and its own text.
    delivery_status: Mapped[DeliveryStatus | None] = mapped_column(
        _choice(DeliveryStatus, "delivery_status")
    )
    delivery_status_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    delivery_error_code: Mapped[int | None]
    delivery_error: Mapped[str | None] = mapped_column(Text)

    lead: Mapped[Lead] = relationship(back_populates="messages")
    # Mapped (not just a foreign key) so the unit of work deletes messages before their drafts.
    draft: Mapped["Draft | None"] = relationship(back_populates="messages")


class DeliveryReport(InWorkspace, Base):
    """A delivery status for a message not stored yet: the channel can report before the send's
    transaction commits. Applied by the worker once the message exists; dropped after a while
    (a message sent outside Wingman never appears)."""

    __tablename__ = "delivery_reports"
    __table_args__ = (
        _by("external_message_id"),
        _by("received_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    channel: Mapped[str] = mapped_column(String(32))
    external_message_id: Mapped[str] = mapped_column(String(255), index=True)
    status: Mapped[DeliveryStatus] = mapped_column(_choice(DeliveryStatus, "report_status"))
    at: Mapped[datetime] = mapped_column(UTCDateTime)
    error_code: Mapped[int | None]
    error: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)


class Draft(InWorkspace, Base):
    """A reply the assistant wrote, with everything needed to trace and measure it later.

    The list fields are plain JSON: assign a new list to change them, don't mutate in place.
    """

    __tablename__ = "drafts"
    __table_args__ = (
        _by("lead_id"),
        _by("status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    status: Mapped[DraftStatus] = mapped_column(
        _choice(DraftStatus, "status"), default="pending", index=True
    )
    categories: Mapped[list[str]] = mapped_column(JSON, default=list)
    reply: Mapped[str] = mapped_column(Text)
    # What was actually sent, when the owner edited the reply first.
    final_text: Mapped[str | None] = mapped_column(Text)
    citations: Mapped[list[str]] = mapped_column(JSON, default=list)
    # Tap buttons for the lead (BW-94), copied from the first cited FAQ that has any, never
    # written by the model; None for a draft without buttons. The owner may send without them.
    buttons: Mapped[list[str] | None] = mapped_column(JSON)
    needs_human: Mapped[bool] = mapped_column(default=False)
    needs_human_reason: Mapped[str] = mapped_column(Text, default="")
    # Each failure is {"code": ..., "detail": ...}.
    check_failures: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(Text)
    # Why an automatic send of this draft failed, as a sentence for the owner (it may say the
    # reply could have reached the lead anyway).
    send_error: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str] = mapped_column(String(100))
    prompt_version: Mapped[str] = mapped_column(String(64))
    knowledge_version: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cache_read_tokens: Mapped[int] = mapped_column(default=0)
    cache_write_tokens: Mapped[int] = mapped_column(default=0)
    # What the drafting call cost at list price (BW-85); None for a model Wingman doesn't list.
    cost_usd: Mapped[float | None] = mapped_column(Float)
    # The newest inbound message this draft answers.
    covers_up_to_message_id: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Who decided it: "desk" (the dashboard), "auto" (sent automatically) or the name a
    # business's system gave through the API. Null for drafts closed by events (superseded,
    # expired, a reply recorded by the business's system) and for drafts decided before it.
    decided_by: Mapped[str | None] = mapped_column(String(100))

    lead: Mapped[Lead] = relationship(back_populates="drafts")
    # The outbound messages that carried this draft.
    messages: Mapped[list[Message]] = relationship(back_populates="draft", order_by="Message.id")


class CategorySetting(Base):
    """Whether replies in a question category wait for approval or go out automatically."""

    __tablename__ = "category_settings"

    workspace_id: Mapped[int] = _workspace_key()
    category_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    mode: Mapped[CategoryMode] = mapped_column(_choice(CategoryMode, "mode"), default="approval")
    changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class SettingsChange(InWorkspace, Base):
    """One change to how Wingman behaves (BW-90): a category's or stage's mode, the drafting
    model and effort, the reply wait, or a workspace's own settings (BW-120: secrets as hints
    only), with who made it. Written in the change's own commit,
    with its `settings.changed` event."""

    __tablename__ = "settings_changes"
    __table_args__ = (_by(),)

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # category_mode, stage_mode, drafting, reply_wait or workspace; workspace_status or
    # api_key for what the host did (BW-121)
    setting: Mapped[str] = mapped_column(String(20))
    # The category's or stage's id; None for the others.
    target: Mapped[str | None] = mapped_column(String(64))
    before: Mapped[dict[str, Any]] = mapped_column(JSON)
    after: Mapped[dict[str, Any]] = mapped_column(JSON)
    # The key's name, or "dashboard".
    by: Mapped[str] = mapped_column(String(60))
    # A plain column, like messages.api_key_id: a revoked key's changes stay.
    api_key_id: Mapped[int | None] = mapped_column(index=True)
    # Switched to automatic before it was ready.
    forced: Mapped[bool] = mapped_column(default=False)


class DraftingSetting(InWorkspace, Base):
    """The model and effort the owner chose on the Settings page. At most one row a
    workspace; with none, the environment's starting values apply."""

    __tablename__ = "drafting_settings"
    __table_args__ = (_unique("drafting_settings"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    model: Mapped[str] = mapped_column(String(100))
    effort: Mapped[Effort] = mapped_column(_choice(Effort, "effort"))
    changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class ReplyWaitSetting(InWorkspace, Base):
    """How long to wait after a lead's last message before drafting, as the owner chose it on
    the Settings page. At most one row a workspace; with none, settings.yaml's debounce_seconds
    applies."""

    __tablename__ = "reply_wait_settings"
    __table_args__ = (_unique("reply_wait_settings"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    seconds: Mapped[int]
    changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class IntegrationSetting(InWorkspace, Base):
    """Where replies to relay leads and events go, and the secrets that sign them, as your
    system set them with `PUT /api/integration` (BW-129). At most one row a workspace; a part
    left null (both its columns) falls back to `.env`. The secrets are needed to sign, so they
    are kept as given and never shown again (core/integration.py)."""

    __tablename__ = "integration_settings"
    __table_args__ = (_unique("integration_settings"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    relay_send_url: Mapped[str | None] = mapped_column(Text)
    relay_secret: Mapped[str | None] = mapped_column(Text)
    events_url: Mapped[str | None] = mapped_column(Text)
    events_secret: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # The name of the API key that set them.
    updated_by: Mapped[str] = mapped_column(String(60))


class WorkspaceSetting(Base):
    """One of a workspace's own settings (BW-120, core/workspace_settings.py), by its name in
    `settings.WorkspaceFields`. No row: not set (for the default workspace, `.env`'s value
    applies)."""

    __tablename__ = "workspace_settings"

    workspace_id: Mapped[int] = _workspace_key()
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    # As text; a secret's is ciphertext (core/secrets.py).
    value: Mapped[str] = mapped_column(Text)
    # What may be shown of a secret; null for a setting that isn't one.
    hint: Mapped[str | None] = mapped_column(String(20))
    changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # The key's name, or "dashboard".
    changed_by: Mapped[str] = mapped_column(String(60))


class SentOfferings(InWorkspace, Base):
    """The offerings the business's own system sent (`PUT /api/offerings`, BW-130), which replace
    the knowledge folder's (offerings.yaml or offerings_url) while the row exists. At most one row
    a workspace; none: the folder's offerings apply. Kept so a restart starts with them."""

    __tablename__ = "sent_offerings"
    __table_args__ = (_unique("sent_offerings"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # The accepted list as canonical JSON (sorted keys, no spacing), as the loader reads it.
    body: Mapped[str] = mapped_column(Text)
    # When the system last sent them, the same list again included.
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Event(InWorkspace, Base):
    """One event for the business's own system (EVENTS_URL), written in the transaction that made
    the change and delivered later, in order per lead. `payload` is exactly the JSON posted."""

    __tablename__ = "events"
    # For each lead's earliest pending event, without reading the delivered ones.
    __table_args__ = (_by("status", "lead_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # Unique per event, so the receiver can drop a repeat.
    event_id: Mapped[str] = mapped_column(String(36), unique=True)
    type: Mapped[str] = mapped_column(String(40))
    lead_id: Mapped[int | None] = mapped_column(index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    status: Mapped[EventStatus] = mapped_column(
        _choice(EventStatus, "event_status"), default="pending", index=True
    )
    attempts: Mapped[int] = mapped_column(default=0)
    # None: due now. Set after a failed attempt.
    next_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    first_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    delivered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Why the last attempt failed: an HTTP status or an error type, never a body.
    last_error: Mapped[str | None] = mapped_column(String(200))


class LeadSignal(InWorkspace, Base):
    """Something the drafter noticed about a lead, with the lead's own words (checked to be in
    the message it names). Stored only when new or changed: the latest row of each type is the
    lead's current view."""

    __tablename__ = "lead_signals"
    __table_args__ = (_by("lead_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    type: Mapped[str] = mapped_column(String(32))
    strength: Mapped[str] = mapped_column(String(8))
    # What the signal is about, from its kinds in signals.yaml (objection: price). Stored in the
    # column first named for objections, the only signal with kinds before BW-75.
    kind: Mapped[str | None] = mapped_column("objection", String(16))
    quote: Mapped[str] = mapped_column(Text)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"))
    draft_id: Mapped[int | None] = mapped_column(ForeignKey("drafts.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class LeadInterest(InWorkspace, Base):
    """A change in how interested a lead looks (BW-76): one row each time the level changes,
    with the reasons and the version of the rules that decided it."""

    __tablename__ = "lead_interest"
    __table_args__ = (_by("lead_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    level: Mapped[str] = mapped_column(_choice(InterestLevel, "interest_level"))
    reasons: Mapped[list[str]] = mapped_column(JSON, default=list)
    rules_version: Mapped[str] = mapped_column(String(16))
    # The lead's level and reasons just before (None the first time). Kept here because the
    # reasons can change without the level, which writes no snapshot.
    previous_level: Mapped[str | None] = mapped_column(
        _choice(InterestLevel, "interest_previous_level")
    )
    previous_reasons: Mapped[list[str] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


# How a lead came to be about an offering (BW-74): the owner chose it on the Desk, the
# click-to-WhatsApp ad the lead arrived from maps to it, or the model inferred it (a suggestion
# until the owner confirms it).
OfferingHow = Literal["owner", "ad", "model"]


class LeadOffering(InWorkspace, Base):
    """Which offering a lead is about, with history: one row per change. See
    `core.lead_offerings` for which row counts."""

    __tablename__ = "lead_offerings"
    __table_args__ = (_by("lead_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    offering_id: Mapped[str] = mapped_column(String(64))
    how: Mapped[str] = mapped_column(_choice(OfferingHow, "offering_how"))
    # The ad's id, for `how="ad"`.
    ad_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class LeadStage(InWorkspace, Base):
    """A lead entering a stage of the path (BW-78): one row per move, with why."""

    __tablename__ = "lead_stages"
    __table_args__ = (_by("lead_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    stage: Mapped[str] = mapped_column(String(64))
    previous_stage: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)
    # When what moved it happened (an event's occurred_at); `created_at` is when it was worked out.
    entered_at: Mapped[datetime] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class LeadOutcome(InWorkspace, Base):
    """How a step a person does went (BW-80): a call converted the lead, maybe, not interested
    or no answer, with the owner's reason. Converted also stores an `outcome_positive` lead event,
    which moves the lead on along the path; not interested closes the lead as lost."""

    __tablename__ = "lead_outcomes"
    __table_args__ = (
        _unique("lead_outcomes", "external_id"),
        _by("lead_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    outcome: Mapped[Outcome] = mapped_column(_choice(Outcome, "outcome"))
    reason: Mapped[str] = mapped_column(Text, default="")
    # The lead's stage when it was recorded.
    stage: Mapped[str | None] = mapped_column(String(64))
    source: Mapped[OutcomeSource] = mapped_column(_choice(OutcomeSource, "outcome_source"))
    # The business's system's id for it (API), stored once; None from the Desk.
    external_id: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class LeadConversion(InWorkspace, Base):
    """A lead converted (BW-82): path.yaml's confirmation template was sent to it, or someone
    marked it converted. Once per lead and offering (`offering_id` is "" when the lead had none);
    becomes the `lead.converted` event."""

    __tablename__ = "lead_conversions"
    __table_args__ = (
        UniqueConstraint("lead_id", "offering_id"),
        _by("lead_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    offering_id: Mapped[str] = mapped_column(String(64), default="")
    how: Mapped[ConversionHow] = mapped_column(_choice(ConversionHow, "conversion_how"))
    # The confirmation message, for `sent` and `reported`.
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id"))
    # When it converted: the confirmation's time, or when it was marked.
    converted_at: Mapped[datetime] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class TemplateSend(InWorkspace, Base):
    """A template Wingman sends a Cloud API lead (BW-81), or a stage proposes sending.

    `values` maps each variable ("body 1", "header 1", "button 1 1") to the value it was given;
    `proposed` is what Wingman filled in, so an edit can be told from a send as proposed."""

    __tablename__ = "template_sends"
    __table_args__ = (
        _unique("template_sends", "external_id"),
        _by("lead_id"),
        _by("status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    template: Mapped[str] = mapped_column(String(255))
    language: Mapped[str] = mapped_column(String(32))
    source: Mapped[TemplateSendSource] = mapped_column(
        _choice(TemplateSendSource, "template_send_source")
    )
    # The stage that proposed it; None for one sent by hand.
    stage: Mapped[str | None] = mapped_column(String(64), index=True)
    status: Mapped[TemplateSendStatus] = mapped_column(
        _choice(TemplateSendStatus, "template_send_status"), index=True
    )
    proposed: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)
    values: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)
    # Why the last try to send it failed, for the owner.
    send_error: Mapped[str | None] = mapped_column(Text)
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id"))
    # The business's system's id for it (API), stored once.
    external_id: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    decided_by: Mapped[str | None] = mapped_column(String(32))
    # Goes up with every change (sent, dismissed, failed, values edited), so an open Desk's
    # live cursor sees it (`core.live`).
    revision: Mapped[int] = mapped_column(default=1, server_default="1")


@event.listens_for(TemplateSend, "before_update")
def _next_revision(_mapper, _connection, target: TemplateSend) -> None:
    target.revision = (target.revision or 0) + 1


class StageSetting(Base):
    """Whether a stage's template action waits for the owner or is sent automatically (BW-81),
    switched on the Settings page like a category's mode."""

    __tablename__ = "stage_settings"

    workspace_id: Mapped[int] = _workspace_key()
    stage_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    mode: Mapped[CategoryMode] = mapped_column(_choice(CategoryMode, "stage_mode"))
    changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class LeadBrief(InWorkspace, Base):
    """The owner's notes on a lead and the suggested opening line for a call (BW-80), one row a
    lead. The opening line is the only model-written part of the brief; it was written for the
    conversation up to `opening_message_id`, and is offered again once a newer message arrives."""

    __tablename__ = "lead_briefs"
    __table_args__ = (_by("lead_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), unique=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    notes_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    opening_line: Mapped[str | None] = mapped_column(Text)
    opening_message_id: Mapped[int | None]
    opening_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class LeadEvent(InWorkspace, Base):
    """Something that happened to a lead in the business's own system (BW-73): a payment, a
    cancellation, or one of the path's own events, passed in through the API, or recorded on the
    Desk (Mark paid, Cancelled; `external_id` starts `desk:`). It can move the lead along the
    path (core/stages.py). `external_id` is the system's id for it, stored once."""

    __tablename__ = "lead_events"
    __table_args__ = (
        _unique("lead_events", "external_id"),
        _by("lead_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    external_id: Mapped[str] = mapped_column(String(255))
    event: Mapped[str] = mapped_column(String(255))
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime)
    data: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


KnowledgeHow = Literal["start", "save", "reload", "restore", "sync"]


class KnowledgeVersion(InWorkspace, Base):
    """A copy of the knowledge files as they went live (BW-59), so a bad edit can be seen and
    undone. Only the newest `knowledge.versions.KEEP` are kept. Offerings fetched from an API are
    not part of the copy: only the files are."""

    __tablename__ = "knowledge_versions"
    __table_args__ = (_by(),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # The knowledge version drafts record. Not unique: restoring old files brings an old id back.
    version: Mapped[str] = mapped_column(String(64), index=True)
    went_live_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    how: Mapped[KnowledgeHow] = mapped_column(_choice(KnowledgeHow, "knowledge_how"))
    # The names of the files that differ from the version before.
    changed: Mapped[list[str]] = mapped_column(JSON)
    # File name -> text, for the files that existed (offerings.yaml is absent with offerings_url).
    files: Mapped[dict[str, str]] = mapped_column(JSON)
    # The repo commit the files came from (BW-111): set for `sync`, None for everything else.
    commit: Mapped[str | None] = mapped_column(String(64))


KnowledgeDraftState = Literal["open", "conflict"]


class KnowledgeDraft(InWorkspace, Base):
    """The owner's unpublished knowledge edits in repo mode (BW-113): commits on one draft
    branch, checked but not live. At most one a workspace. `files` holds the draft's text of each
    file it changes (None: the draft deletes it), so it reads without GitHub; `bases` the
    `file_version` of each such file on the base it was last reconciled with, to tell when the
    base changed it too (a conflict)."""

    __tablename__ = "knowledge_drafts"
    __table_args__ = (_by(),)

    id: Mapped[int] = mapped_column(primary_key=True)
    branch: Mapped[str] = mapped_column(String(255))
    # The base commit the branch is built on, and the branch's newest commit.
    base_commit: Mapped[str] = mapped_column(String(64))
    head_commit: Mapped[str] = mapped_column(String(64))
    files: Mapped[dict[str, str | None]] = mapped_column(JSON)
    bases: Mapped[dict[str, str]] = mapped_column(JSON)
    # The files that differ from the live ones, in the usual order.
    changed: Mapped[list[str]] = mapped_column(JSON)
    # The knowledge version the draft set would go live as; None when it fails the checks.
    version: Mapped[str | None] = mapped_column(String(64))
    problems: Mapped[list[str]] = mapped_column(JSON)
    state: Mapped[KnowledgeDraftState] = mapped_column(
        _choice(KnowledgeDraftState, "knowledge_draft_state")
    )
    # Files the base changed too, while the draft changes them (state `conflict`).
    conflicts: Mapped[list[str]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


KnowledgePullState = Literal["opening", "open", "merged", "closed"]


class KnowledgePull(InWorkspace, Base):
    """A pull request Wingman opened on the knowledge repo (BW-115): the owner's draft
    (`kind` "draft"), or a change Wingman makes itself (BW-116). The row is reserved
    (`opening`, no number yet) before GitHub is asked, so an unknown outcome is looked up by
    branch later instead of opening a second one. `merged` and `closed` rows are history."""

    __tablename__ = "knowledge_pulls"
    __table_args__ = (_by(),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    branch: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(255))
    number: Mapped[int | None] = mapped_column()
    url: Mapped[str | None] = mapped_column(String(500))
    state: Mapped[KnowledgePullState] = mapped_column(
        _choice(KnowledgePullState, "knowledge_pull_state")
    )
    # The branch's newest commit GitHub reported, and the commit a merge made on the base.
    head_commit: Mapped[str | None] = mapped_column(String(64))
    merge_commit: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class SetupProposal(InWorkspace, Base):
    """One run of the setup agent (BW-67): what it proposed for templates.yaml and path.yaml, as
    each file's text before and after and the diff between them, with its reasons, the missing
    templates, the problems `wingman check` found, and what the run cost. The owner reviews it on
    the Setup page (BW-68), approving or rejecting each change."""

    __tablename__ = "setup_proposals"
    __table_args__ = (_by(),)

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    model: Mapped[str] = mapped_column(String(100))
    effort: Mapped[str] = mapped_column(String(20))
    prompt_version: Mapped[str] = mapped_column(String(40))
    summary: Mapped[str] = mapped_column(Text, default="")
    # File name -> {"before": text or None (no file yet), "after": text}, for changed files.
    files: Mapped[dict[str, Any]] = mapped_column(JSON)
    # File name -> unified diff.
    diffs: Mapped[dict[str, str]] = mapped_column(JSON)
    # [{"what": ..., "reason": ...}]
    reasons: Mapped[list[dict[str, str]]] = mapped_column(JSON)
    # [{"purpose": ..., "state": "missing" | "not_approved", "templates": [...]}]
    gaps: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    problems: Mapped[list[str]] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(default=0)
    # Why there is no proposal (a refusal, an API error, no proposal recorded), or None.
    error: Mapped[str | None] = mapped_column(String(200))
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cache_read_tokens: Mapped[int] = mapped_column(default=0)
    cache_write_tokens: Mapped[int] = mapped_column(default=0)
    # List price in US dollars; None for a model Wingman doesn't list.
    cost_usd: Mapped[float | None] = mapped_column(Float)
    # What the owner decided (BW-68): change id -> {"state": "approved" | "rejected", "at": ...,
    # "version": the knowledge version an approval made}. None: nothing decided yet.
    decisions: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # File name -> the `file_version` the proposal expects on disk, after its own approvals. A
    # file missing here is expected as it was when the proposal was made ("before").
    seen: Mapped[dict[str, str] | None] = mapped_column(JSON)


class TemplateDraft(InWorkspace, Base):
    """A new template drafted for a gap (BW-69): the current version, its problems against
    Meta's rules, and every version before it, the agent's and the owner's. `state` is draft,
    approved (ready to submit) or discarded."""

    __tablename__ = "template_drafts"
    __table_args__ = (_by(),)

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    purpose: Mapped[str] = mapped_column(String(20))
    state: Mapped[str] = mapped_column(String(20), default="draft")
    # The current version (`drafts.Draft` as a dict); None if the first drafting failed.
    draft: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    problems: Mapped[list[str]] = mapped_column(JSON, default=list)
    # The owner's latest note for regenerating, kept for the next regeneration.
    note: Mapped[str | None] = mapped_column(Text)
    # [{"by": "agent" | "owner", "at": ..., "draft": ..., "problems": [...], "note": ...,
    #   "model": ..., "cost_usd": ...}], oldest first.
    history: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    # Why the last drafting gave no draft (a refusal, an API error), or None.
    error: Mapped[str | None] = mapped_column(String(200))
    model: Mapped[str] = mapped_column(String(100), default="")
    # Every drafting call for it, at list price; None if any model isn't listed.
    cost_usd: Mapped[float | None] = mapped_column(Float)
    # Goes up with every change, so the live cursor (and open Setup pages) notice it.
    revision: Mapped[int] = mapped_column(default=1)
    # On WhatsApp (BW-70): Meta's id once submitted, its review status (pending, approved,
    # rejected, paused, disabled) and reason, and the category Meta gave it if not the draft's.
    meta_id: Mapped[str | None] = mapped_column(String(40))
    meta_status: Mapped[str | None] = mapped_column(String(20))
    meta_reason: Mapped[str | None] = mapped_column(Text)
    meta_category: Mapped[str | None] = mapped_column(String(20))
    submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # The knowledge version that added it to templates.yaml once approved.
    added_version: Mapped[str | None] = mapped_column(String(64))
    # In repo mode, the knowledge pull request (`knowledge_pulls.id`) the approved submission
    # was written into (BW-116): it is in templates.yaml once that merges. A plain column.
    added_pull_id: Mapped[int | None] = mapped_column()
    # The Meta status and category last sent as `template.status_changed` ("status|category"),
    # so a decision committed before its event was written is still sent on Meta's retry.
    announced: Mapped[str | None] = mapped_column(String(64))


class ApiKey(InWorkspace, Base):
    """A key another system calls the API with (BW-84). Only a hash of the secret is kept; the
    secret itself is shown once, when the key is made. A revoked key is refused at once."""

    __tablename__ = "api_keys"
    __table_args__ = (_by(),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60))
    source: Mapped[str] = mapped_column(_choice(ApiKeySource, "api_key_source"))
    # SHA-256 of the secret, hex. The secret is random and long, so a fast hash is enough.
    secret_hash: Mapped[str] = mapped_column(String(64), unique=True)
    # What the owner sees to tell keys apart: the secret's start ("wm_live_ab12…"), never more.
    hint: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class ApiCall(InWorkspace, Base):
    """One `/api/` call made with a key (BW-84): the route's pattern (never the raw path, which
    can hold a phone number), the answer's status and how long it took. Nothing from the body."""

    __tablename__ = "api_calls"
    __table_args__ = (
        _by("at"),
        _by("day"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"), index=True)
    method: Mapped[str] = mapped_column(String(10))
    route: Mapped[str] = mapped_column(String(200))
    status: Mapped[int]
    duration_ms: Mapped[int]
    at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    # The UTC day of `at`, so per-day totals group the same way on SQLite and Postgres.
    day: Mapped[date] = mapped_column(Date, index=True)


class ClaudeAccount(InWorkspace, Base):
    """What a workspace was told about its Claude account (BW-125, core/claude_accounts.py), so it
    is told once. At most one row a workspace."""

    __tablename__ = "claude_accounts"
    __table_args__ = (_unique("claude_accounts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # The first day of the last month its budget was reached in.
    budget_month: Mapped[date | None] = mapped_column(Date)
    # A digest of its own key that Anthropic last refused, and when.
    refused_key: Mapped[str | None] = mapped_column(String(64))
    refused_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Grows with each change, for the live cursor.
    revision: Mapped[int] = mapped_column(default=0)


class ClaudeCall(InWorkspace, Base):
    """One call Wingman made to Claude, and what it cost (BW-85), against the API key that caused
    it: the key that passed in the message a draft answers, or the key that asked for it. None:
    Wingman itself (the dashboard, the Cloud API, the CLI)."""

    __tablename__ = "claude_calls"
    __table_args__ = (_by("day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    api_key_id: Mapped[int | None] = mapped_column(ForeignKey("api_keys.id"), index=True)
    kind: Mapped[str] = mapped_column(_choice(ClaudeCallKind, "claude_call_kind"))
    # The workspace's own key, or the host's (BW-125). Never the key itself.
    paid_by: Mapped[str] = mapped_column(
        _choice(ClaudePaidBy, "claude_call_paid_by"), default="host", server_default="host"
    )
    # The draft, lead (opening line), setup proposal or template draft it was for.
    ref_id: Mapped[int | None]
    model: Mapped[str] = mapped_column(String(100))
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cache_read_tokens: Mapped[int] = mapped_column(default=0)
    cache_write_tokens: Mapped[int] = mapped_column(default=0)
    # At list price; None for a model Wingman doesn't list.
    cost_usd: Mapped[float | None] = mapped_column(Float)
    at: Mapped[datetime] = mapped_column(UTCDateTime)
    # The UTC day of `at`, grouped on like `ApiCall.day`.
    day: Mapped[date] = mapped_column(Date, index=True)
