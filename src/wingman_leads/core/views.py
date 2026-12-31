"""Read-only views the dashboard is built on: the approval queue, every lead's chat and one lead's
conversation."""

import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import (
    Integer,
    Select,
    Text,
    and_,
    case,
    cast,
    func,
    literal,
    or_,
    select,
    type_coerce,
)
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.functions import FunctionElement

from wingman_leads.core.messaging import REPLY_WINDOW, MessagingCore
from wingman_leads.db.base import UTCDateTime
from wingman_leads.db.models import Draft, InterestLevel, Lead, LeadOffering, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace


@dataclass(frozen=True)
class LeadView:
    lead: Lead
    # The conversation, both directions, in the order it happened: the newest `limit` of it.
    messages: list[Message]
    # Every draft for the lead, oldest first, whatever became of it.
    drafts: list[Draft]
    pending_draft: Draft | None
    # Whether free text can still be sent (the lead wrote within the last 24 hours).
    window_open: bool
    # How many older messages `messages` leaves out.
    earlier: int = 0


@dataclass(frozen=True)
class ChatSummary:
    """One lead's chat as the Leads page lists it."""

    lead: Lead
    # The newest message either way, or None for a lead with no messages yet.
    last_message: Message | None
    message_count: int
    # A draft waits for the owner.
    waiting: bool
    # The lead wrote after the last reply or "handled", and no draft waits yet.
    unanswered: bool
    # The draft waiting for the owner (the newest, if somehow there are several).
    pending_draft: Draft | None = None
    # Our newest message to the lead, for whether it was delivered.
    last_reply: Message | None = None
    # When the lead's oldest unanswered message was sent, for an open chat.
    waiting_since: datetime | None = None
    # The categories of the lead's newest draft, whatever became of it; None before any draft.
    categories: list[str] | None = None
    # The lead wrote after the newest message the owner has seen in this chat.
    unread: bool = False

    @property
    def open(self) -> bool:
        return self.waiting or self.unanswered


# Rows per page on the Leads page.
PER_PAGE = 50

ChatStatus = Literal["open", "waiting", "unanswered", "answered"]
PriorityLevel = Literal["high", "normal", "low"]


@dataclass(frozen=True)
class OfferingChoice:
    """Leads about one offering, as `core.lead_offerings` decides it (BW-77): the newest link
    by the owner, else by an ad, else the model's guess, counting only offerings still in the
    knowledge; a lead with none of those is about the `current` offering, if there is one."""

    id: str
    # The offering ids in the knowledge.
    known: frozenset[str]
    # The offering marked current, which an unlinked lead falls back to.
    current: str | None = None


@dataclass(frozen=True)
class ChatFilter:
    """What the Leads page narrows chats down to. None means any."""

    status: ChatStatus | None = None
    priority: PriorityLevel | None = None
    category: str | None = None
    channel: str | None = None
    # Part of the name, phone number or any message, ignoring case.
    q: str | None = None
    # Only leads first seen at or after this time.
    created_since: datetime | None = None
    # How interested the lead looks (BW-76). A lead not worked out yet matches no level.
    interest: InterestLevel | None = None
    offering: OfferingChoice | None = None
    # Only leads at one of these stages of the path (BW-78), e.g. its human stages to call.
    stages: frozenset[str] | None = None
    # Leave out leads closed as lost (BW-80): the call list does.
    open_only: bool = False


@dataclass(frozen=True)
class PriorityRules:
    """What working out priority in SQL needs: the time and the business's rules (see
    `core/priority.py`, which this must agree with)."""

    now: datetime
    window_warning_hours: float
    slow_minutes: int
    # Category ids the knowledge marks sensitive.
    sensitive: frozenset[str]
    # Check-failure codes that mean the draft may state something wrong.
    alert_codes: frozenset[str]


def all_chats(
    session: Session,
    *,
    lead_ids: Collection[int] | None = None,
    filters: ChatFilter | None = None,
    rules: PriorityRules | None = None,
    page: int | None = None,
    per_page: int = PER_PAGE,
    order: Literal["activity", "urgent", "interest"] = "activity",
    limit: int | None = None,
    offset: int = 0,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> list[ChatSummary]:
    """Every lead's chat (or only `lead_ids`', or those matching `filters`), the most recent
    activity first (a lead without messages by when it was created). With `page` (from 1), only
    that page of `per_page` rows (or `limit` rows from `offset`). Filtering and paging happen in
    the database, in one query.

    `order="urgent"` puts the chat whose reply window closes soonest first, then the one that
    has waited longest. `order="interest"` puts warm leads first, then cool (with leads not
    worked out yet), then cold, each the one that wrote last first (BW-77). A `priority`
    filter needs `rules`."""
    parts = _ChatParts(workspace_id)
    query = parts.where(
        for_workspace(
            select(
                Lead,
                parts.last,
                parts.counts.c.n,
                parts.counts.c.last_in_id,
                parts.counts.c.waiting_since,
                parts.pending,
                parts.reply,
                parts.newest_draft.c.categories,
            ),
            Lead,
            workspace_id,
        ),
        lead_ids,
        filters,
        rules,
    )
    if order == "urgent":
        query = query.order_by(
            Lead.last_inbound_at.is_(None),
            Lead.last_inbound_at,
            parts.counts.c.waiting_since.is_(None),
            parts.counts.c.waiting_since,
            Lead.id,
        )
    elif order == "interest":
        query = query.order_by(*BY_INTEREST)
    else:
        query = query.order_by(
            func.coalesce(parts.last.created_at, Lead.created_at).desc(),
            Lead.id.desc(),
        )
    if page is not None:
        query = query.limit(per_page).offset((max(page, 1) - 1) * per_page)
    elif limit is not None:
        query = query.limit(limit).offset(offset)
    chats = []
    for lead, last, n, last_in_id, since, draft, reply, categories in session.execute(query):
        unanswered = (
            draft is None
            and last_in_id is not None
            and last_in_id > (lead.resolved_up_to_message_id or 0)
        )
        chats.append(
            ChatSummary(
                lead=lead,
                last_message=last,
                message_count=n or 0,
                waiting=draft is not None,
                unanswered=unanswered,
                pending_draft=draft,
                last_reply=reply,
                waiting_since=since if draft is not None or unanswered else None,
                categories=categories,
                unread=(
                    last_in_id is not None and last_in_id > (lead.owner_seen_up_to_message_id or 0)
                ),
            )
        )
    return chats


def count_chats(
    session: Session,
    *,
    filters: ChatFilter | None = None,
    rules: PriorityRules | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> int:
    """How many chats `all_chats` would list with these filters, over every page. One query."""
    parts = _ChatParts(workspace_id)
    inner = parts.where(
        for_workspace(select(Lead.id), Lead, workspace_id), None, filters, rules
    ).subquery()
    return session.scalar(select(func.count()).select_from(inner)) or 0


# Warm first, then cool and leads not worked out yet, then cold; within a level, the lead that
# wrote last first (a lead that never wrote by when it was created, after those that did).
BY_INTEREST = (
    case((Lead.interest == "warm", 0), (Lead.interest == "cold", 2), else_=1),
    Lead.last_inbound_at.is_(None),
    Lead.last_inbound_at.desc(),
    Lead.created_at.desc(),
    Lead.id.desc(),
)


def offering_leads(choice: OfferingChoice, workspace_id: int):
    """The condition for leads about `choice` (see `OfferingChoice`); agrees with
    `core.lead_offerings.current_many`."""
    how = case((LeadOffering.how == "owner", 0), (LeadOffering.how == "ad", 1), else_=2)
    ranked = (
        for_workspace(
            select(
                LeadOffering.lead_id,
                LeadOffering.offering_id,
                func.row_number()
                .over(partition_by=LeadOffering.lead_id, order_by=(how, LeadOffering.id.desc()))
                .label("rank"),
            ),
            LeadOffering,
            workspace_id,
        )
        .where(
            LeadOffering.how.in_(("owner", "ad", "model")),
            LeadOffering.offering_id.in_(sorted(choice.known)),
        )
        .subquery()
    )
    linked = select(ranked.c.lead_id).where(ranked.c.rank == 1)
    about = Lead.id.in_(linked.where(ranked.c.offering_id == choice.id))
    if choice.id == choice.current:
        return or_(about, Lead.id.not_in(linked))
    return about


class _ChatParts:
    """The joins every chat query shares: per-lead counts, the newest message, the pending
    draft, our newest reply and the newest draft's categories."""

    def __init__(self, workspace_id: int) -> None:
        self._workspace_id = workspace_id
        # Resolution goes by id (see `Lead.resolved_up_to_message_id`), so this does too.
        unresolved_in = (Message.direction == "in") & (
            Message.id > func.coalesce(Lead.resolved_up_to_message_id, 0)
        )
        self.counts = (
            for_workspace(
                select(
                    Message.lead_id,
                    func.count().label("n"),
                    func.max(Message.id).filter(Message.direction == "in").label("last_in_id"),
                    func.max(Message.id).filter(Message.direction == "out").label("last_out_id"),
                    # Typed, so SQLite's text comes back as an aware datetime.
                    type_coerce(
                        func.min(case((unresolved_in, Message.created_at))), UTCDateTime
                    ).label("waiting_since"),
                ),
                Message,
                workspace_id,
            )
            .join(Lead, Lead.id == Message.lead_id)
            .group_by(Message.lead_id)
            .subquery()
        )
        # The newest message by its own time: a late-delivered older message gets a higher id.
        ranked = for_workspace(
            select(
                Message.id,
                Message.lead_id,
                func.row_number()
                .over(
                    partition_by=Message.lead_id,
                    order_by=(Message.created_at.desc(), Message.id.desc()),
                )
                .label("rank"),
            ),
            Message,
            workspace_id,
        ).subquery()
        self.newest = select(ranked.c.id, ranked.c.lead_id).where(ranked.c.rank == 1).subquery()
        # A new message supersedes the pending draft, so there is at most one; the newest wins.
        pending_ranked = (
            for_workspace(
                select(
                    Draft.id,
                    Draft.lead_id,
                    func.row_number()
                    .over(partition_by=Draft.lead_id, order_by=Draft.id.desc())
                    .label("rank"),
                ),
                Draft,
                workspace_id,
            )
            .where(Draft.status == "pending")
            .subquery()
        )
        self.pending_id = (
            select(pending_ranked.c.id, pending_ranked.c.lead_id)
            .where(pending_ranked.c.rank == 1)
            .subquery()
        )
        self.newest_draft = _newest_drafts(workspace_id)
        self.last = aliased(Message, name="last_message")
        self.reply = aliased(Message, name="last_reply")
        self.pending = aliased(Draft, name="pending_draft")

    def where(
        self,
        query: Select,
        lead_ids: Collection[int] | None,
        filters: ChatFilter | None,
        rules: PriorityRules | None,
    ) -> Select:
        """`query` over leads with every part joined and the filters applied."""
        c = self.counts.c
        query = (
            query.select_from(Lead)
            .outerjoin(self.counts, c.lead_id == Lead.id)
            .outerjoin(self.newest, self.newest.c.lead_id == Lead.id)
            .outerjoin(self.last, self.last.id == self.newest.c.id)
            .outerjoin(self.pending_id, self.pending_id.c.lead_id == Lead.id)
            .outerjoin(self.pending, self.pending.id == self.pending_id.c.id)
            .outerjoin(self.reply, self.reply.id == c.last_out_id)
            .outerjoin(self.newest_draft, self.newest_draft.c.lead_id == Lead.id)
        )
        if lead_ids is not None:
            query = query.where(Lead.id.in_(lead_ids))
        if filters is None:
            return query

        waiting = self.pending.id.is_not(None)
        unresolved = func.coalesce(c.last_in_id, 0) > func.coalesce(
            Lead.resolved_up_to_message_id, 0
        )
        is_open = or_(waiting, unresolved)
        statuses = {
            "open": is_open,
            "waiting": waiting,
            "unanswered": and_(~waiting, unresolved),
            "answered": ~is_open,
        }
        if filters.status is not None:
            query = query.where(statuses[filters.status])
        if filters.priority is not None:
            if rules is None:
                raise ValueError("a priority filter needs the priority rules")
            query = query.where(self._priority(filters.priority, is_open, rules))
        if filters.category is not None:
            query = query.where(_holds(self.newest_draft.c.categories, filters.category))
        if filters.channel is not None:
            query = query.where(Lead.channel == filters.channel)
        if filters.created_since is not None:
            query = query.where(Lead.created_at >= filters.created_since)
        if filters.interest is not None:
            query = query.where(Lead.interest == filters.interest)
        if filters.offering is not None:
            query = query.where(offering_leads(filters.offering, self._workspace_id))
        if filters.stages is not None:
            query = query.where(Lead.stage.in_(sorted(filters.stages)))
        if filters.open_only:
            query = query.where(Lead.lost_at.is_(None))
        if filters.q:
            q = filters.q.strip()
            in_messages = for_workspace(select(Message.lead_id), Message, self._workspace_id).where(
                _finds(Message.body, q)
            )
            query = query.where(
                or_(
                    _finds(Lead.display_name, q),
                    _finds(Lead.external_id, q),
                    Lead.id.in_(in_messages),
                )
            )
        return query

    def _priority(self, level: str, is_open, rules: PriorityRules):
        """The SQL form of `core.priority.chat_priority`'s level."""
        now = rules.now
        window_open = and_(
            Lead.last_inbound_at.is_not(None), Lead.last_inbound_at >= now - REPLY_WINDOW
        )
        reasons = [
            Lead.last_inbound_at
            <= now - REPLY_WINDOW + timedelta(hours=rules.window_warning_hours),
            *(_holds(self.pending.check_failures, code) for code in rules.alert_codes),
            *(_holds(self.pending.categories, c) for c in rules.sensitive),
            self.pending.needs_human.is_(True),
            self.reply.delivery_status == "failed",
            func.coalesce(self.pending.send_error, "") != "",
            self.counts.c.waiting_since < now - timedelta(minutes=rules.slow_minutes),
        ]
        # CASE, so a NULL (no draft, no reply) counts as "no" rather than unknown.
        urgent = case((or_(*reasons), True), else_=False)
        if level == "low":
            return or_(~is_open, ~window_open)
        if level == "high":
            return and_(is_open, window_open, urgent.is_(True))
        return and_(is_open, window_open, urgent.is_(False))


def _holds(column, value: str):
    """Whether a stored JSON column holds `value` as a whole string (`"price"`, quotes
    included), compared exactly: case matters and nothing is a wildcard. Plain text search on
    the stored JSON, so it works the same on SQLite and Postgres."""
    return _Position(cast(column, Text), json.dumps(value)) > 0


def _finds(column, text: str):
    """Whether `column` contains `text`, ignoring case in any script ("JOSÉ" finds "José").
    Nothing in `text` is a wildcard."""
    return _Position(_Fold(column), _Fold(literal(text, Text))) > 0


class _Fold(FunctionElement):
    """Text with its case folded: Python's casefold on SQLite (whose lower() knows only ASCII,
    registered in `make_engine`), lower() on Postgres, which knows Unicode."""

    type = Text()
    inherit_cache = True


@compiles(_Fold)
def _fold_default(element, compiler, **kw):
    return f"lower({compiler.process(element.clauses, **kw)})"


@compiles(_Fold, "sqlite")
def _fold_sqlite(element, compiler, **kw):
    return f"wingman_casefold({compiler.process(element.clauses, **kw)})"


class _Position(FunctionElement):
    """Where `needle` starts in `text` (1-based; 0 when absent), case-sensitively."""

    type = Integer()
    inherit_cache = True


@compiles(_Position)
def _position_default(element, compiler, **kw):
    return f"instr({compiler.process(element.clauses, **kw)})"


@compiles(_Position, "postgresql")
def _position_postgres(element, compiler, **kw):
    return f"strpos({compiler.process(element.clauses, **kw)})"


def _newest_drafts(workspace_id: int):
    """Each lead's newest draft: its lead and categories."""
    ranked = for_workspace(
        select(
            Draft.lead_id,
            Draft.categories,
            func.row_number()
            .over(partition_by=Draft.lead_id, order_by=Draft.id.desc())
            .label("rank"),
        ),
        Draft,
        workspace_id,
    ).subquery()
    return select(ranked.c.lead_id, ranked.c.categories).where(ranked.c.rank == 1).subquery()


def open_by_category(session: Session, workspace_id: int = DEFAULT_WORKSPACE_ID) -> dict[str, int]:
    """How many open chats are about each category (by its newest draft), largest first. One
    query, however many leads; a chat in several categories counts in each."""
    newest = _newest_drafts(workspace_id)
    last_in = (
        for_workspace(
            select(Message.lead_id, func.max(Message.id).label("last_in_id")),
            Message,
            workspace_id,
        )
        .where(Message.direction == "in")
        .group_by(Message.lead_id)
        .subquery()
    )
    pending = for_workspace(select(Draft.lead_id), Draft, workspace_id).where(
        Draft.status == "pending"
    )
    rows = session.execute(
        for_workspace(select(newest.c.categories), Lead, workspace_id)
        .join(Lead, Lead.id == newest.c.lead_id)
        .outerjoin(last_in, last_in.c.lead_id == Lead.id)
        .where(
            Lead.id.in_(pending)
            | (last_in.c.last_in_id > func.coalesce(Lead.resolved_up_to_message_id, 0))
        )
    ).scalars()
    counts: dict[str, int] = {}
    for categories in rows:
        for category_id in dict.fromkeys(categories or []):
            counts[category_id] = counts.get(category_id, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def pending_queue(session: Session, workspace_id: int = DEFAULT_WORKSPACE_ID) -> list[Draft]:
    """Drafts waiting for the owner, oldest first (ties in creation order)."""
    return list(
        session.scalars(
            for_workspace(select(Draft), Draft, workspace_id)
            .where(Draft.status == "pending")
            .order_by(Draft.created_at, Draft.id)
        )
    )


def lead_view(
    session: Session,
    lead_id: int,
    *,
    now: datetime,
    limit: int | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> LeadView:
    """One lead's conversation with its drafts: every message, or the newest `limit`.
    Raises `LookupError` for an unknown lead."""
    lead = get_in_workspace(session, Lead, lead_id, workspace_id)
    if lead is None:
        raise LookupError(f"no lead with id {lead_id}")
    newest_first = (
        for_workspace(select(Message), Message, workspace_id)
        .where(Message.lead_id == lead_id)
        .order_by(Message.id.desc())
    )
    if limit is not None:
        newest_first = newest_first.limit(limit)
    messages = list(reversed(session.scalars(newest_first).all()))
    total = (
        session.scalar(
            for_workspace(select(func.count()), Message, workspace_id).where(
                Message.lead_id == lead_id
            )
        )
        or 0
    )
    drafts = list(
        session.scalars(
            for_workspace(select(Draft), Draft, workspace_id)
            .where(Draft.lead_id == lead_id)
            .order_by(Draft.id)
        )
    )
    # A new message supersedes the pending draft, so there is at most one; the newest wins.
    pending = next((d for d in reversed(drafts) if d.status == "pending"), None)
    return LeadView(
        lead=lead,
        messages=messages,
        drafts=drafts,
        pending_draft=pending,
        window_open=MessagingCore.window_open(lead, now),
        earlier=total - len(messages),
    )
