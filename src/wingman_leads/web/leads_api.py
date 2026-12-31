"""The leads on the messaging API.

`GET /api/leads` (BW-77): the Leads page's list for a system connected over the API (a call
list, say), in the same order (warm, then cool, then cold; whoever wrote last first) and with
the same filters. `lead.interest_changed` events push changes; this is for showing the list and
catching up. Interest moves while you page, so a lead can move between pages; page through
quickly or narrow the list with filters.

`GET /api/leads/{id}`, `GET /api/leads/{id}/messages` and `POST /api/leads/{id}/offering`
(BW-86): one lead as the Desk shows it, its conversation, and the Desk's offering choice.

Auth and error shape are the messaging API's (`web/api.py`).
"""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wingman_leads.core import conversions, lead_facts, lead_offerings, signals, stages
from wingman_leads.core.views import ChatFilter, ChatStatus, ChatSummary, all_chats, count_chats
from wingman_leads.db.models import (
    Draft,
    InterestLevel,
    Lead,
    LeadConversion,
    LeadOutcome,
    LeadSignal,
    Message,
)
from wingman_leads.db.models import LeadOffering as LeadOfferingRow
from wingman_leads.db.scope import for_workspace, get_in_workspace
from wingman_leads.knowledge.models import Knowledge
from wingman_leads.web.api import PREFIX, ApiError, ErrorBody, holder_of, needs, workspace_of

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

router = APIRouter(prefix=PREFIX)


class Interest(BaseModel):
    level: InterestLevel
    reasons: list[str] = Field(description="Why, in plain words, from the business's rules.")
    rules_version: str | None = Field(description="The rules that decided it (rules.yaml).")
    checked_at: datetime | None = Field(description="When it was last worked out.")


class LeadOffering(BaseModel):
    id: str = Field(description="The offering's id in the knowledge.")
    name: str
    how: Literal["owner", "ad", "model", "current"] = Field(
        description="Who linked it: the owner, a click-to-WhatsApp ad, the model's guess, or "
        "`current` when nothing links the lead and it is the offering marked current."
    )
    suggested: bool = Field(description="The model's guess, not yet confirmed by the owner.")


class LeadStageOut(BaseModel):
    id: str = Field(description="The stage's id in path.yaml.")
    name: str
    kind: Literal["human", "assistant"] | None = Field(
        description="`human`: a person does it (a call); null when the path no longer has it."
    )
    removed: bool = Field(description="The path no longer has this stage.")
    entered_at: datetime | None
    reason: str | None = Field(description="What moved the lead in.")


class LeadSummary(BaseModel):
    id: int = Field(description="Wingman's lead id.")
    channel: str
    external_id: str = Field(description="The channel's lead id.")
    display_name: str | None
    source: str | None
    status: Literal["waiting", "unanswered", "answered"] = Field(
        description="`waiting`: a draft waits for a person; `unanswered`: the lead wrote and "
        "nothing answered yet; `answered`: neither."
    )
    interest: Interest | None = Field(
        description="How interested the lead looks; null until first worked out."
    )
    offering: LeadOffering | None = Field(description="Which offering the lead is about.")
    stage: LeadStageOut | None = Field(
        description="Where the lead is on path.yaml; null before its first stage."
    )
    created_at: datetime
    last_inbound_at: datetime | None = Field(description="When the lead last wrote.")
    last_message_at: datetime | None = Field(description="The newest message either way.")


class LeadList(BaseModel):
    leads: list[LeadSummary]
    total: int = Field(description="How many leads match, over every page.")
    next_offset: int | None = Field(
        description="Pass as `offset` for the next page; null on the last page."
    )


@router.get(
    "/leads",
    dependencies=[needs("knowledge")],
    response_model=LeadList,
    responses={
        401: {"model": ErrorBody, "description": "Missing or wrong API key."},
        422: {"model": ErrorBody, "description": "A filter is not valid."},
    },
    summary="List leads, the warmest first",
    description="Warm leads first, then cool (with leads not worked out yet), then cold; "
    "within each, the lead that wrote last first. The same order and filters as the Leads "
    "page. Every lead is listed: interest only orders them.",
)
def list_leads(
    request: Request,
    interest: Annotated[
        InterestLevel | None, Query(description="Only leads at this level.")
    ] = None,
    offering: Annotated[
        str | None, Query(description="Only leads about this offering (its id).")
    ] = None,
    status: Annotated[
        ChatStatus | None,
        Query(description="`open` is `waiting` or `unanswered`."),
    ] = None,
    channel: Annotated[str | None, Query(description="`whatsapp_cloud` or `relay`.")] = None,
    stage: Annotated[str | None, Query(description="Only leads at this stage (its id).")] = None,
    to_call: Annotated[
        bool, Query(description="Only leads at a stage a person does (`kind: human`).")
    ] = False,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> LeadList:
    deps = request.app.state.deps
    k = holder_of(request).current
    about = None
    if offering is not None:
        about = lead_offerings.choice(k, offering)
        if about is None:
            raise ApiError(422, "invalid_request", f"No offering '{offering}' in the knowledge.")
    if stage is not None and (k.path is None or stages.index(k.path, stage) is None):
        raise ApiError(422, "invalid_request", f"No stage '{stage}' in path.yaml.")
    filters = ChatFilter(
        status=status,
        channel=channel,
        interest=interest,
        offering=about,
        stages=stages.stage_filter(k.path, stage, to_call),
        open_only=to_call,
    )
    workspace_id = workspace_of(request)
    with deps.session_factory() as session:
        total = count_chats(session, filters=filters, workspace_id=workspace_id)
        chats = all_chats(
            session,
            filters=filters,
            order="interest",
            limit=limit,
            offset=offset,
            workspace_id=workspace_id,
        )
        links = lead_offerings.current_many(session, [c.lead.id for c in chats], k, workspace_id)
        leads = [_summary(c, links[c.lead.id], k) for c in chats]
    more = offset + limit < total
    return LeadList(leads=leads, total=total, next_offset=offset + limit if more else None)


def _summary(chat: ChatSummary, link: lead_offerings.Link | None, k: Knowledge) -> LeadSummary:
    lead = chat.lead
    if chat.waiting:
        status = "waiting"
    elif chat.unanswered:
        status = "unanswered"
    else:
        status = "answered"
    return LeadSummary(
        id=lead.id,
        channel=lead.channel,
        external_id=lead.external_id,
        display_name=lead.display_name,
        source=lead.source,
        status=status,
        interest=(
            Interest(
                level=lead.interest,
                reasons=list(lead.interest_reasons or []),
                rules_version=lead.interest_rules_version,
                checked_at=lead.interest_checked_at,
            )
            if lead.interest
            else None
        ),
        offering=(
            LeadOffering(
                id=link.offering.id,
                name=link.offering.name,
                how=link.how,
                suggested=link.suggested,
            )
            if link
            else None
        ),
        stage=_stage(stages.stage_view(k.path, lead)),
        created_at=lead.created_at,
        last_inbound_at=lead.last_inbound_at,
        last_message_at=chat.last_message.created_at if chat.last_message else None,
    )


def _stage(view: dict | None) -> LeadStageOut | None:
    if view is None:
        return None
    return LeadStageOut(**view)


# ---------------------------------------------------------------- one lead (BW-86)

MESSAGES_LIMIT = 50
MAX_MESSAGES_LIMIT = 200

LeadKey = Literal["wingman_id", "external_id"]
_LOOKUP = {
    404: {"model": ErrorBody, "description": "`lead_not_found`."},
    409: {
        "model": ErrorBody,
        "description": "`ambiguous_lead`: leads on several channels have this external id; "
        "pass `channel`.",
    },
}


class OfferingChange(BaseModel):
    offering_id: str = Field(description="The offering's id in the knowledge.")
    name: str | None = Field(description="Null when the knowledge no longer has it.")
    how: Literal["owner", "ad", "model"] = Field(
        description="The owner's choice (the Desk or `POST /api/leads/{id}/offering`), a "
        "click-to-WhatsApp ad, or the model's guess."
    )
    ad_id: str | None
    at: datetime


class OfferingDetail(LeadOffering):
    history: list[OfferingChange] = Field(
        description="Every link, oldest first. The owner's latest choice wins, then the ad, "
        "then the model's latest guess, then the offering marked current."
    )


class SeenFact(BaseModel):
    fact: str = Field(description="e.g. `offering.price`.")
    label: str = Field(description="As the Desk says it, e.g. `price`.")
    at: datetime = Field(description="When the first message carrying it went out.")


class FactsOut(BaseModel):
    seen: list[SeenFact]
    next_stage: str | None = Field(description="The next stage's id on path.yaml.")
    missing: list[str] = Field(description="Facts the next stage needs the lead hasn't seen.")
    blocked_on: list[str] = Field(
        description="Facts that must be seen before the next stage, which asks for money."
    )


class SignalOut(BaseModel):
    type: str
    label: str = Field(description="As the Desk shows it.")
    strength: str
    kind: str | None = Field(description="For an objection: which kind.")
    quote: str = Field(description="The lead's own words.")
    message_id: int
    at: datetime


class OutcomeOut(BaseModel):
    outcome: Literal["converted", "maybe", "not_interested", "no_answer"]
    reason: str
    stage: str | None
    source: Literal["desk", "api"]
    at: datetime


class ConversionOut(BaseModel):
    offering_id: str | None
    how: str
    label: str = Field(description="As the Desk says it.")
    current: bool = Field(description="For the offering the lead is on now.")
    converted_at: datetime


class PendingDraft(BaseModel):
    id: int
    reply: str
    buttons: list[str] | None = Field(
        description="Tap buttons from the FAQ the reply cites (up to three titles), sent under "
        "the reply unless left out; null when it has none."
    )
    categories: list[str]
    citations: list[str]
    needs_human: bool
    needs_human_reason: str
    send_error: str | None
    covers_up_to_message_id: int
    created_at: datetime


class LeadDetail(LeadSummary):
    offering: OfferingDetail | None = Field(description="Which offering the lead is about.")
    facts: FactsOut | None = Field(
        description="What the lead has seen of its offering and what is still to tell before "
        "the next stage; null without an offering."
    )
    signals: list[SignalOut] = Field(description="The latest signal of each type, newest first.")
    outcomes: list[OutcomeOut] = Field(description="How calls went, newest first.")
    conversions: list[ConversionOut] = Field(description="Newest first.")
    pending_draft: PendingDraft | None = Field(description="A draft waiting for a person.")


class MessageOut(BaseModel):
    id: int
    direction: Literal["in", "out"]
    sender: str
    kind: str = Field(description="`text`, or `other` for an image, a voice note and the like.")
    text: str | None
    template: str | None
    buttons: list[str] | None = Field(
        description="The tap buttons sent under an outbound reply; null when it had none."
    )
    draft_id: int | None
    external_id: str | None = Field(description="The channel's message id.")
    sent_at: datetime
    delivery_status: Literal["sent", "delivered", "read", "failed"] | None = Field(
        description="Outbound only."
    )
    delivery_status_at: datetime | None
    delivery_error_code: int | None
    delivery_error: str | None


class MessagePage(BaseModel):
    messages: list[MessageOut] = Field(description="Newest first.")
    total: int
    next_offset: int | None


class OfferingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offering_id: str = Field(description="An offering's id in the knowledge.")


def _lookup(
    session: Session, workspace_id: int, ref: str, by: LeadKey, channel: str | None
) -> Lead:
    if by == "wingman_id":
        lead = get_in_workspace(session, Lead, int(ref), workspace_id) if ref.isdigit() else None
    else:
        query = for_workspace(select(Lead), Lead, workspace_id).where(Lead.external_id == ref)
        if channel is not None:
            query = query.where(Lead.channel == channel)
        found = list(session.scalars(query.limit(2)))
        if len(found) > 1:
            raise ApiError(
                409, "ambiguous_lead", "Leads on several channels have this id: pass `channel`."
            )
        lead = found[0] if found else None
    if lead is None:
        raise ApiError(404, "lead_not_found", "Wingman has no such lead.")
    return lead


_BY = Annotated[
    LeadKey,
    Query(description="`external_id`: `id` is the channel's lead id (your system's, for relay)."),
]
_CHANNEL = Annotated[
    str | None, Query(description="With `by=external_id`: only leads on this channel.")
]


@router.get(
    "/leads/{ref}",
    dependencies=[needs("knowledge")],
    response_model=LeadDetail,
    responses={401: {"model": ErrorBody, "description": "Missing or wrong API key."}, **_LOOKUP},
    summary="One lead, as the Desk shows it",
    description="Channel and status, offering (how it was picked, and its history), stage and "
    "what moved it in, the facts seen and still to tell, the latest signal of each type, "
    "interest, outcomes and conversions, and the draft waiting for a person.",
)
def get_lead(
    request: Request, ref: str, by: _BY = "wingman_id", channel: _CHANNEL = None
) -> LeadDetail:
    deps = request.app.state.deps
    k = holder_of(request).current
    with deps.session_factory() as session:
        lead = _lookup(session, workspace_of(request), ref, by, channel)
        return _detail(session, lead, k)


@router.get(
    "/leads/{ref}/messages",
    response_model=MessagePage,
    responses={401: {"model": ErrorBody, "description": "Missing or wrong API key."}, **_LOOKUP},
    summary="One lead's conversation, newest first",
)
def lead_messages(
    request: Request,
    ref: str,
    by: _BY = "wingman_id",
    channel: _CHANNEL = None,
    limit: Annotated[int, Query(ge=1, le=MAX_MESSAGES_LIMIT)] = MESSAGES_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> MessagePage:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead = _lookup(session, workspace_of(request), ref, by, channel)
        total = (
            session.scalar(
                for_workspace(select(func.count()), Message, lead.workspace_id).where(
                    Message.lead_id == lead.id
                )
            )
            or 0
        )
        rows = session.scalars(
            for_workspace(select(Message), Message, lead.workspace_id)
            .where(Message.lead_id == lead.id)
            .order_by(Message.id.desc())
            .limit(limit)
            .offset(offset)
        )
        messages = [_message(m) for m in rows]
    more = offset + limit < total
    return MessagePage(messages=messages, total=total, next_offset=offset + limit if more else None)


@router.post(
    "/leads/{ref}/offering",
    dependencies=[needs("knowledge")],
    response_model=LeadDetail,
    responses={
        401: {"model": ErrorBody, "description": "Missing or wrong API key."},
        **_LOOKUP,
        422: {"model": ErrorBody, "description": "No such offering in the knowledge."},
    },
    summary="Say which offering a lead is about",
    description="The same as choosing it on the Desk: kept in the offering history, and wins "
    "over the ad and the model's suggestion. What the old offering had pending is settled "
    "first (a confirmation already sent counts for it); a draft waiting for a person is "
    "superseded and the lead's unanswered messages are drafted again. Choosing the lead's "
    "current choice again changes nothing.",
)
def choose_offering(
    request: Request,
    ref: str,
    body: OfferingBody,
    by: _BY = "wingman_id",
    channel: _CHANNEL = None,
) -> LeadDetail:
    deps = request.app.state.deps
    k = holder_of(request).current
    with deps.session_factory() as session:
        lead = _lookup(session, workspace_of(request), ref, by, channel)
        try:
            lead_offerings.choose(
                session, lead.id, body.offering_id, k, deps.clock(), lead.workspace_id
            )
        except ValueError:
            raise ApiError(
                422, "invalid_request", f"No offering '{body.offering_id}' in the knowledge."
            ) from None
        session.commit()
        return _detail(session, get_in_workspace(session, Lead, lead.id, lead.workspace_id), k)


def _detail(session: Session, lead: Lead, k: Knowledge) -> LeadDetail:
    [chat] = all_chats(session, lead_ids=[lead.id], workspace_id=lead.workspace_id)
    link = lead_offerings.current(session, lead.id, k, lead.workspace_id)
    summary = _summary(chat, link, k)
    history = session.scalars(
        for_workspace(select(LeadOfferingRow), LeadOfferingRow, lead.workspace_id)
        .where(LeadOfferingRow.lead_id == lead.id)
        .order_by(LeadOfferingRow.id)
    )
    names = {o.id: o.name for o in k.offerings}
    offering = (
        OfferingDetail(
            **summary.offering.model_dump(),
            history=[
                OfferingChange(
                    offering_id=r.offering_id,
                    name=names.get(r.offering_id),
                    how=r.how,
                    ad_id=r.ad_id,
                    at=r.created_at,
                )
                for r in history
            ],
        )
        if summary.offering
        else None
    )
    facts = lead_facts.for_lead(session, lead, link.offering if link else None, k)
    now_on = conversions.current(session, lead, k)
    pending = next(
        iter(
            session.scalars(
                for_workspace(select(Draft), Draft, lead.workspace_id)
                .where(Draft.lead_id == lead.id, Draft.status == "pending")
                .order_by(Draft.id.desc())
                .limit(1)
            )
        ),
        None,
    )
    return LeadDetail(
        **summary.model_dump(exclude={"offering"}),
        offering=offering,
        facts=_facts(facts),
        signals=[_signal(s, k) for s in signals.current(session, lead.id, lead.workspace_id)],
        outcomes=[
            OutcomeOut(
                outcome=o.outcome, reason=o.reason, stage=o.stage, source=o.source, at=o.created_at
            )
            for o in session.scalars(
                for_workspace(select(LeadOutcome), LeadOutcome, lead.workspace_id)
                .where(LeadOutcome.lead_id == lead.id)
                .order_by(LeadOutcome.id.desc())
            )
        ],
        conversions=[
            ConversionOut(
                offering_id=c.offering_id or None,
                how=c.how,
                label=conversions.label(c),
                current=now_on is not None and c.id == now_on.id,
                converted_at=c.converted_at,
            )
            for c in session.scalars(
                for_workspace(select(LeadConversion), LeadConversion, lead.workspace_id)
                .where(LeadConversion.lead_id == lead.id)
                .order_by(LeadConversion.converted_at.desc(), LeadConversion.id.desc())
            )
        ],
        pending_draft=_pending(pending) if pending else None,
    )


def _facts(facts: lead_facts.Facts | None) -> FactsOut | None:
    if facts is None:
        return None
    return FactsOut(
        seen=[
            SeenFact(fact=f, label=lead_facts.labels([f])[0], at=at) for f, at in facts.seen.items()
        ],
        next_stage=facts.next_stage.id if facts.next_stage else None,
        missing=facts.missing,
        blocked_on=facts.blocked_on,
    )


def _signal(row: LeadSignal, k: Knowledge) -> SignalOut:
    # The Desk's label, so both say the same.
    from wingman_leads.web.dashboard import _signal as desk_signal

    return SignalOut(
        type=row.type,
        label=desk_signal(row, k)["label"],
        strength=row.strength,
        kind=row.kind,
        quote=row.quote,
        message_id=row.message_id,
        at=row.created_at,
    )


def _pending(draft: Draft) -> PendingDraft:
    return PendingDraft(
        id=draft.id,
        reply=draft.reply,
        buttons=draft.buttons,
        categories=list(draft.categories or []),
        citations=list(draft.citations or []),
        needs_human=draft.needs_human,
        needs_human_reason=draft.needs_human_reason,
        send_error=draft.send_error,
        covers_up_to_message_id=draft.covers_up_to_message_id,
        created_at=draft.created_at,
    )


def _message(m: Message) -> MessageOut:
    return MessageOut(
        id=m.id,
        direction=m.direction,
        sender=m.sender,
        kind=m.kind,
        text=m.body,
        template=m.template,
        buttons=m.buttons,
        draft_id=m.draft_id,
        external_id=m.external_id,
        sent_at=m.created_at,
        delivery_status=m.delivery_status,
        delivery_status_at=m.delivery_status_at,
        delivery_error_code=m.delivery_error_code,
        delivery_error=m.delivery_error,
    )
