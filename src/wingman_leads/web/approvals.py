"""The approval API: a system connected over the API lists Wingman's drafts and decides them in
its own UI, with the same rules and records as the Desk.

`GET /api/drafts` is for catching up; the `draft.needs_approval` and `draft.decided` events do
the pushing. Every action is scoped to one draft and calls the same `core.actions` function as
the Desk, under the same lead lock, so a draft is never decided twice. An action on a draft
that is no longer pending is refused with 409 `draft_not_pending` and the draft's current
status, `decided_by` and `decided_at`, so a retry after a lost response can tell "already done
by me" from "someone else did it". A reply sent without a draft goes through
`POST /api/messages/outbound` instead.

Auth and error shape are the messaging API's (`web/api.py`).
"""

import logging
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.channels.base import ChannelError
from wingman_leads.checks.run import check_reply, mark_facts
from wingman_leads.core import actions
from wingman_leads.core.messaging import WindowClosed
from wingman_leads.db.models import Draft, DraftStatus, Lead, Message
from wingman_leads.db.scope import for_workspace, get_in_workspace
from wingman_leads.knowledge.models import Knowledge
from wingman_leads.web.api import (
    MAX_TEXT,
    PREFIX,
    ApiError,
    ErrorBody,
    holder_of,
    needs,
    workspace_of,
)

log = logging.getLogger(__name__)

# How many of the lead's messages a draft's detail carries, newest last.
RECENT_MESSAGES = 20
DEFAULT_LIMIT = 50
MAX_LIMIT = 200

DecidedBy = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
    Field(description="Who decided, as your system names them (e.g. the operator's name)."),
]

router = APIRouter(prefix=PREFIX)


# ---------------------------------------------------------------- shapes


class LeadRef(BaseModel):
    id: int = Field(description="Wingman's lead id.")
    channel: str
    external_id: str = Field(description="The channel's lead id.")
    display_name: str | None
    source: str | None


class DraftSummary(BaseModel):
    id: int
    status: DraftStatus = Field(description="`pending` while it waits for a person.")
    reply: str = Field(description="What Wingman wrote.")
    final_text: str | None = Field(description="What was actually sent, once it was.")
    buttons: list[str] | None = Field(
        description="Tap buttons from the FAQ the reply cites (up to three titles), sent under "
        "the reply unless left out; null when it has none."
    )
    categories: list[str]
    needs_human: bool
    needs_human_reason: str
    send_error: str | None = Field(description="Why an automatic send of it failed, if it did.")
    created_at: datetime
    decided_at: datetime | None
    decided_by: str | None = Field(
        description="`desk` (Wingman's dashboard), `auto` (sent automatically) or the name your "
        "system gave; null when an event closed it (superseded, expired, your own reply)."
    )
    lead: LeadRef


class CheckFailure(BaseModel):
    code: str
    detail: str | None = None


class FactMarkOut(BaseModel):
    start: int = Field(
        description="Where the fact starts in the text, in Unicode code points (not UTF-16 "
        "units: in JavaScript, index `Array.from(text)`, not `text`)."
    )
    end: int = Field(description="Where it ends (exclusive), in code points.")
    kind: Literal["price", "date", "time", "link", "phone"]
    ok: bool = Field(description="Whether it matches the knowledge.")
    note: str = Field(description="Where it came from, or why it doesn't match.")


_MARKS = Field(
    description="Every price, date, time, link and phone number in the reply, in order, as the "
    "checks judge it against the knowledge now (the Desk's highlights)."
)


class MessageOut(BaseModel):
    id: int
    direction: Literal["in", "out"]
    sender: str | None
    kind: str = Field(description="`text`, or `other` for an image, a voice note and the like.")
    text: str | None = Field(description="Null for a message with no text (e.g. an image).")
    template: str | None
    buttons: list[str] | None = Field(
        description="The tap buttons sent under an outbound reply; null when it had none."
    )
    draft_id: int | None
    sent_at: datetime
    delivery_status: str | None


class DraftDetail(DraftSummary):
    citations: list[str] = Field(description="The knowledge entries the reply relies on.")
    check_failures: list[CheckFailure] = Field(
        description="The fact checks it failed when it was drafted (what routed it)."
    )
    fact_marks: list[FactMarkOut] = _MARKS
    checks_now: list[CheckFailure] = Field(
        description="The fact checks it fails against the knowledge now, which may have "
        "changed since it was drafted; agrees with `fact_marks`."
    )
    covers_up_to_message_id: int = Field(description="The newest lead message it answers.")
    messages: list[MessageOut] = Field(
        description=f"The lead's last {RECENT_MESSAGES} messages, oldest first."
    )


class DraftList(BaseModel):
    drafts: list[DraftSummary] = Field(description="Newest first.")
    next_cursor: int | None = Field(
        description="Pass as `cursor` for the next page; null on the last page."
    )


class SendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decided_by: DecidedBy
    text: str | None = Field(
        None,
        max_length=MAX_TEXT,
        description="An edited reply. Left out, the draft goes as written; different from it "
        "(ignoring surrounding spaces), the draft becomes `sent_edited`.",
    )
    without_buttons: bool = Field(
        False,
        description="Send without the draft's tap buttons. Left out, a draft's buttons go with "
        "it, edited text or not.",
    )

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("an edited reply can't be blank; leave text out to send the draft")
        return value


class ReplyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decided_by: DecidedBy
    text: str = Field(max_length=MAX_TEXT, description="The person's own reply.")

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("the reply can't be blank")
        return value


class HandledBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decided_by: DecidedBy


class CheckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=MAX_TEXT, description="The reply as the person has edited it.")

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("the text can't be blank")
        return value


class DraftCheck(BaseModel):
    fact_marks: list[FactMarkOut] = _MARKS
    check_failures: list[CheckFailure] = Field(
        description="The fact checks the text fails against the knowledge now."
    )


_NOT_FOUND = {404: {"model": ErrorBody, "description": "No draft with this id."}}
_ACTION_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorBody, "description": "Missing or wrong API key."},
    **_NOT_FOUND,
    409: {
        "model": ErrorBody,
        "description": "`draft_not_pending` (with `draft`: its status, decided_by, decided_at) "
        "or `window_closed` (the lead's last message is over 24 hours old; the draft is saved "
        "`expired`).",
    },
    422: {"model": ErrorBody, "description": "The body is not valid."},
}


# ---------------------------------------------------------------- reading


@router.get(
    "/drafts",
    response_model=DraftList,
    responses={401: _ACTION_ERRORS[401], 422: _ACTION_ERRORS[422]},
    summary="List drafts",
    description="Newest first, for catching up after downtime; events push the changes.",
)
def list_drafts(
    request: Request,
    status: Annotated[
        Literal[DraftStatus, "all"], Query(description="A draft status, or `all`.")
    ] = "pending",
    lead_id: Annotated[int | None, Query(description="Only this lead's drafts.")] = None,
    since: Annotated[
        AwareDatetime | None, Query(description="Only drafts written at or after this time.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[int | None, Query(description="`next_cursor` of the page before.")] = None,
) -> DraftList:
    query = for_workspace(select(Draft, Lead), Draft, workspace_of(request)).join(
        Lead, Lead.id == Draft.lead_id
    )
    if status != "all":
        query = query.where(Draft.status == status)
    if lead_id is not None:
        query = query.where(Draft.lead_id == lead_id)
    if since is not None:
        query = query.where(Draft.created_at >= since)
    if cursor is not None:
        query = query.where(Draft.id < cursor)
    with request.app.state.deps.session_factory() as session:
        rows = session.execute(query.order_by(Draft.id.desc()).limit(limit + 1)).all()
        drafts = [_summary(draft, lead) for draft, lead in rows[:limit]]
    more = len(rows) > limit
    return DraftList(drafts=drafts, next_cursor=drafts[-1].id if more else None)


@router.get(
    "/drafts/{draft_id}",
    dependencies=[needs("knowledge")],
    response_model=DraftDetail,
    responses={401: _ACTION_ERRORS[401], **_NOT_FOUND},
    summary="One draft, with what a person needs to judge it",
)
def get_draft(draft_id: int, request: Request) -> DraftDetail:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        return _detail(session, workspace_of(request), draft_id, holder_of(request).current)


@router.post(
    "/drafts/{draft_id}/check",
    dependencies=[needs("knowledge")],
    response_model=DraftCheck,
    responses={401: _ACTION_ERRORS[401], **_NOT_FOUND, 422: _ACTION_ERRORS[422]},
    summary="Fact-check an edited reply",
    description="Marks and checks `text` as the draft's reply, with its citations, against the "
    "knowledge now. Changes nothing and calls no model; any status.",
)
def check_draft(draft_id: int, body: CheckBody, request: Request) -> DraftCheck:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        draft = get_in_workspace(session, Draft, draft_id, workspace_of(request))
        if draft is None:
            raise ApiError(404, "unknown_draft", "There is no draft with this id.")
        marks, failures = _judged(draft, body.text, holder_of(request).current)
    return DraftCheck(fact_marks=marks, check_failures=failures)


# ---------------------------------------------------------------- deciding


@router.post(
    "/drafts/{draft_id}/send",
    dependencies=[needs("channels")],
    response_model=DraftSummary,
    responses={
        **_ACTION_ERRORS,
        502: {"model": ErrorBody, "description": "The channel didn't send; still pending."},
    },
    summary="Send a draft, as written or edited",
)
def send(draft_id: int, body: SendBody, request: Request) -> DraftSummary:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        _lead_of(session, workspace_of(request), draft_id)
        _decide(
            session,
            workspace_of(request),
            draft_id,
            lambda: actions.approve(
                session,
                draft_id,
                core=deps.core,
                now=deps.clock(),
                final_text=body.text,
                decided_by=body.decided_by,
                without_buttons=body.without_buttons,
            ),
        )
        return _after(session, workspace_of(request), draft_id, "send")


@router.post(
    "/drafts/{draft_id}/reply",
    dependencies=[needs("channels")],
    response_model=DraftSummary,
    responses={
        **_ACTION_ERRORS,
        502: {"model": ErrorBody, "description": "The channel didn't send; still pending."},
    },
    summary="Reply in the person's own words instead of the draft",
    description="The draft becomes `replied_by_owner`; the text is sent as the owner.",
)
def reply(draft_id: int, body: ReplyBody, request: Request) -> DraftSummary:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead_id = _lead_of(session, workspace_of(request), draft_id)
        _decide(
            session,
            workspace_of(request),
            draft_id,
            lambda: actions.reply_myself(
                session,
                lead_id,
                body.text.strip(),
                core=deps.core,
                now=deps.clock(),
                decided_by=body.decided_by,
                draft_id=draft_id,
            ),
        )
        return _after(session, workspace_of(request), draft_id, "reply")


@router.post(
    "/drafts/{draft_id}/handled-outside",
    response_model=DraftSummary,
    responses=_ACTION_ERRORS,
    summary="Mark a draft handled outside the chat",
    description="Nothing is sent; the draft becomes `handled_outside` (a call, in person).",
)
def handled_outside(draft_id: int, body: HandledBody, request: Request) -> DraftSummary:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead_id = _lead_of(session, workspace_of(request), draft_id)
        _decide(
            session,
            workspace_of(request),
            draft_id,
            lambda: actions.handled_outside(
                session,
                lead_id,
                now=deps.clock(),
                decided_by=body.decided_by,
                draft_id=draft_id,
                workspace_id=workspace_of(request),
            ),
        )
        return _after(session, workspace_of(request), draft_id, "handled-outside")


def _decide(session: Session, workspace_id: int, draft_id: int, act) -> None:
    """Run an action, turning its refusals into API errors."""
    try:
        act()
    except actions.DraftNotPending:
        draft = get_in_workspace(session, Draft, draft_id, workspace_id, populate_existing=True)
        raise ApiError(
            409,
            "draft_not_pending",
            f"This draft is no longer waiting for a person (status: {draft.status}).",
            extra={
                "draft": {
                    "id": draft.id,
                    "status": draft.status,
                    "decided_by": draft.decided_by,
                    "decided_at": _iso(draft.decided_at),
                }
            },
        ) from None
    except WindowClosed:
        raise ApiError(
            409,
            "window_closed",
            "The lead's last message is more than 24 hours old, so WhatsApp allows no free "
            "text; the draft was saved as expired.",
        ) from None
    except ChannelError as failed:
        raise ApiError(502, "send_failed", str(failed), extra={"reason": failed.reason}) from None
    except ValueError:
        raise ApiError(
            422, "empty_draft", "This draft is empty; send it with an edited text."
        ) from None


def _lead_of(session: Session, workspace_id: int, draft_id: int) -> int:
    lead_id = session.scalar(
        for_workspace(select(Draft.lead_id), Draft, workspace_id).where(Draft.id == draft_id)
    )
    if lead_id is None:
        raise ApiError(404, "unknown_draft", "There is no draft with this id.")
    return lead_id


def _after(session: Session, workspace_id: int, draft_id: int, action: str) -> DraftSummary:
    draft = get_in_workspace(session, Draft, draft_id, workspace_id, populate_existing=True)
    log.info("API: draft %d %s → %s", draft_id, action, draft.status)
    return _summary(draft, get_in_workspace(session, Lead, draft.lead_id, workspace_id))


def _detail(session: Session, workspace_id: int, draft_id: int, k: Knowledge) -> DraftDetail:
    draft = get_in_workspace(session, Draft, draft_id, workspace_id)
    if draft is None:
        raise ApiError(404, "unknown_draft", "There is no draft with this id.")
    lead = get_in_workspace(session, Lead, draft.lead_id, workspace_id)
    recent = list(
        session.scalars(
            for_workspace(select(Message), Message, workspace_id)
            .where(Message.lead_id == lead.id)
            .order_by(Message.id.desc())
            .limit(RECENT_MESSAGES)
        )
    )
    stored = [CheckFailure(**f) for f in draft.check_failures or []]
    if draft.reply:
        marks, now = _judged(draft, draft.reply, k)
    else:
        marks, now = [], stored
    return DraftDetail(
        **_summary(draft, lead).model_dump(),
        citations=list(draft.citations or []),
        check_failures=stored,
        fact_marks=marks,
        checks_now=now,
        covers_up_to_message_id=draft.covers_up_to_message_id,
        messages=[_message(m) for m in reversed(recent)],
    )


def _judged(draft: Draft, text: str, k: Knowledge) -> tuple[list[FactMarkOut], list[CheckFailure]]:
    """`text` judged as the Desk's reply card judges a draft: at the draft's own time (so
    "this Sat" means what it meant then), against the knowledge `k` as it is now."""
    citations = list(draft.citations or [])
    marks = mark_facts(text, citations, k, draft.created_at)
    failures = check_reply(text, citations, list(draft.categories or []), k, draft.created_at)
    return (
        [FactMarkOut(**asdict(m)) for m in marks],
        [CheckFailure(**f.to_dict()) for f in failures],
    )


def _summary(draft: Draft, lead: Lead) -> DraftSummary:
    return DraftSummary(
        id=draft.id,
        status=draft.status,
        reply=draft.reply,
        final_text=draft.final_text,
        buttons=draft.buttons,
        categories=list(draft.categories or []),
        needs_human=draft.needs_human,
        needs_human_reason=draft.needs_human_reason,
        send_error=draft.send_error,
        created_at=draft.created_at,
        decided_at=draft.decided_at,
        decided_by=draft.decided_by,
        lead=LeadRef(
            id=lead.id,
            channel=lead.channel,
            external_id=lead.external_id,
            display_name=lead.display_name,
            source=lead.source,
        ),
    )


def _message(message: Message) -> MessageOut:
    return MessageOut(
        id=message.id,
        direction=message.direction,
        sender=message.sender,
        kind=message.kind,
        text=message.body,
        template=message.template,
        buttons=message.buttons,
        draft_id=message.draft_id,
        sent_at=message.created_at,
        delivery_status=message.delivery_status,
    )


def _iso(at: datetime | None) -> str | None:
    return at.isoformat() if at is not None else None
