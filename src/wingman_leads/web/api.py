"""The messaging API, for a business that runs its own system in front of its WhatsApp number.

That system passes each lead message it receives to `POST /api/messages/inbound`, and tells
Wingman about every message it sent the lead itself (a template, a flow, a person in its own
chat) with `POST /api/messages/outbound`. Leads passed in this way live on the `relay` channel.
Drafts waiting for a person can be listed and decided under `/api/drafts` (web/approvals.py).
Leads are listed, the warmest first, with `GET /api/leads`; one lead is read with
`GET /api/leads/{ref}` and `.../messages`, and its offering chosen with
`POST /api/leads/{ref}/offering` (web/leads_api.py). Its call brief and the template sends its
stage proposes are under `/api/leads/{ref}/brief` and `/api/leads/{ref}/templates/proposals`
(web/lead_actions_api.py).

The knowledge files are read and saved, and its versions restored, under `/api/knowledge`
(web/knowledge_api.py), with the editor's checks; the business's own offerings are sent with
`PUT /api/offerings` (web/offerings_api.py), replacing the folder's. The setup agent's runs
and proposals, and template drafts, are under `/api/setup` (web/setup_api.py); how Wingman
behaves (modes, drafting, the reply wait) under `/api/settings` (web/settings_api.py); where
replies to relay leads and events go, and their secrets, under `/api/integration`
(web/integration_api.py, BW-129); the
Overview's numbers and outgoing event deliveries under `/api/metrics` and `/api/events`
(web/metrics_api.py).
What happened to a lead in that system (a payment, a cancellation, one of the path's own events)
is passed in with `POST /api/leads/events`, and how a call went with `POST /api/leads/outcomes`.
The OpenAPI document is at `/api/openapi.json`.

Every `/api/` route needs `Authorization: Bearer <key>`, with a key made on the Settings page
(or `WINGMAN_API_KEY`, kept as the key "from .env"), checked before the request body is read. A
revoked key is refused at once. Every call made with a key is recorded against it: the route's
pattern, the status and how long it took (`core/api_keys.py`); `GET /api/usage` sums them. A key
never opens the dashboard, and a dashboard login never opens the API.

A key belongs to one workspace, a business with its own leads, and opens only that: the key alone
says which, and a row of another workspace is a 404 like an id that doesn't exist. A suspended
workspace's keys get `403 workspace_suspended`. Each workspace has its own knowledge and channels:
while its knowledge doesn't load or doesn't pass its checks, the routes that need it answer
`409 knowledge_not_ready`, with what is wrong in `problems`, and only that workspace's do; its
replies go to its own system or WhatsApp number, and its events to its own address, signed with
its own secrets. Its leads are drafted for in the background, and its setup runs made, with the
host's Claude key (BW-124); the other routes that call Claude answer another workspace's key
`409 not_ready`, with `claude` in `missing`, until each has its own key (BW-125). The host makes,
changes and suspends workspaces under `/api/admin` (web/admin_api.py), with its own key
(`WINGMAN_ADMIN_KEY`), which opens nothing else.

Errors are JSON: `{"error": {"code": ..., "message": ...}}`, with `problems` for an invalid
body. Nothing here logs message text, lead ids, the body or the key.
"""

import json
import logging
import secrets
import time
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, Response
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from wingman_leads.channels.base import UNKNOWN_OUTCOMES, ChannelError
from wingman_leads.core import (
    api_keys,
    conversions,
    lead_offerings,
    outcomes,
    redraft,
    template_sends,
)
from wingman_leads.core.delivery import alert, handle_failure, record_status
from wingman_leads.core.messaging import InboundResult
from wingman_leads.db.models import Lead, LeadEvent, LeadOutcome, Message, TemplateSend
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.models import SYSTEM_EVENTS
from wingman_leads.knowledge.workspaces import KnowledgeNotReady
from wingman_leads.settings import ResolvedSettings

log = logging.getLogger(__name__)

PREFIX = "/api"
ADMIN_PREFIX = f"{PREFIX}/admin"
# Tries again at once to load knowledge that isn't ready.
RELOAD_ROUTE = f"{PREFIX}/knowledge/reload"
CHANNEL = "relay"
# WhatsApp's own limit for a text message.
MAX_TEXT = 4096
# The most a lead event's `data` may take, as compact JSON: an amount or a ticket code, not a file.
MAX_EVENT_DATA = 2048

ExternalId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)]


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        headers: dict | None = None,
        extra: dict[str, Any] | None = None,
    ):
        self.status, self.code, self.message, self.headers = status, code, message, headers
        # More fields for the error object, e.g. a refused draft's current state.
        self.extra = extra or {}
        super().__init__(message)


class ErrorDetail(BaseModel):
    code: str = Field(description="A stable code, e.g. `unauthorized` or `invalid_request`.")
    message: str = Field(description="What went wrong, in a plain sentence.")
    problems: list[dict[str, str] | str] | None = Field(
        None,
        description="For `invalid_request`: each field and what is wrong with it. For "
        "`knowledge_not_ready`, `invalid_knowledge` and `draft_failing`: what is wrong with the "
        "knowledge, a line each.",
    )
    draft: dict[str, Any] | None = Field(
        None,
        description="For `draft_not_pending`: the draft's `id`, `status`, `decided_by` and "
        "`decided_at` now.",
    )
    reason: str | None = Field(None, description="For `send_failed`: why the channel refused.")
    missing: list[str] | None = Field(
        None,
        description="For `not_ready`: what this workspace doesn't have yet (`claude`).",
    )


class ErrorBody(BaseModel):
    error: ErrorDetail


def workspace_of(request: Request) -> int:
    """The workspace a call is about: its key's, and nothing else says it (BW-121)."""
    return request.state.api_key.workspace_id


def needs(*parts: Literal["knowledge", "claude"]) -> Any:
    """For a route that uses the workspace's knowledge, or the process's Claude client.

    Knowledge is each workspace's own (BW-122): when it doesn't load or pass its checks, the
    route answers `409 knowledge_not_ready` with the problems; when it does, the route takes it
    from `holder_of(request)`. The Claude client is the host's until BW-125 gives each workspace
    its own, so another workspace's key is answered `409 not_ready`, before anything is looked
    up. The worker and the setup agent (`/api/setup`) use it for every workspace (BW-124), and
    record the spend in the workspace's. The functions of `core` that only such routes call still
    work on the default workspace; whoever opens a route to the others passes them
    `workspace_of(request)` too.

    Channels need no such line (BW-123): a route takes its workspace's from
    `deps.core_for(workspace_of(request))`, never from `deps.core`."""
    hosted = [part for part in parts if part != "knowledge"]

    async def ready(request: Request) -> None:
        if workspace_of(request) == DEFAULT_WORKSPACE_ID:
            return
        if hosted:
            raise ApiError(
                409,
                "not_ready",
                f"This call needs {' and '.join(hosted)}, which this workspace doesn't have yet.",
                extra=dict(missing=hosted),
            )
        # Built from files, GitHub or an offerings API when it isn't yet: off the event loop.
        await run_in_threadpool(holder_of, request)

    ready.needs = parts
    return Depends(ready)


def holder_of(request: Request) -> KnowledgeHolder:
    """The knowledge of the call's workspace, the same one for the whole call. `ApiError`
    `409 knowledge_not_ready` when it can't be used."""
    holder = getattr(request.state, "holder", None)
    if holder is None:
        route = getattr(request.scope.get("route"), "path", None)
        try:
            holder = request.app.state.deps.holders.get(
                workspace_of(request), retry=route == RELOAD_ROUTE
            )
        except KnowledgeNotReady as exc:
            raise ApiError(
                409,
                "knowledge_not_ready",
                "This workspace's knowledge doesn't load or doesn't pass its checks (see "
                "problems). Put it right, then POST /api/knowledge/reload.",
                extra=dict(problems=exc.problems),
            ) from None
        request.state.holder = holder
    return holder


def resolved_of(request: Request) -> ResolvedSettings:
    """The settings of the call's workspace, as they are now."""
    return request.app.state.deps.resolved_for(workspace_of(request))


class InboundMessage(BaseModel):
    """A message a lead sent, as the business's system received it."""

    model_config = ConfigDict(extra="forbid")

    external_lead_id: ExternalId = Field(
        description="The lead's id in your system, e.g. their WhatsApp number. One lead per id."
    )
    external_message_id: ExternalId = Field(
        description="Your system's id for this message (e.g. Meta's `wamid`). Sending the same "
        "id again changes nothing and answers `duplicate: true`."
    )
    kind: Literal["text", "other"] = Field(
        "text",
        description="`text` for words the lead typed or tapped; `other` for anything else (an "
        "image, a voice note), which a person answers.",
    )
    body: str | None = Field(
        None, max_length=MAX_TEXT, validate_default=True, description="The text; needed for `text`."
    )
    label: str | None = Field(
        None,
        pattern=r"^[a-z_]{1,32}$",
        description="For `other`: what it was, e.g. `image` or `audio`.",
    )
    sent_at: AwareDatetime | None = Field(
        None,
        description="When the lead sent it, with a time zone. Defaults to now; a time in the "
        "future counts as now.",
    )
    display_name: Name | None = Field(None, description="The lead's name, if your system has one.")
    ad_id: ExternalId | None = Field(
        None,
        description="The click-to-WhatsApp ad the lead came from (Meta's `referral.source_id`), "
        "if any. A lead from an ad listed in path.yaml `ads` is about that ad's offering.",
    )

    @field_validator("body")
    @classmethod
    def _text_needs_body(cls, value: str | None, info: ValidationInfo) -> str | None:
        if info.data.get("kind", "text") == "text" and (value is None or not value.strip()):
            raise ValueError("a text message needs a body that isn't blank")
        return value


class OutboundMessage(BaseModel):
    """A message the business's system sent the lead itself, not through Wingman."""

    model_config = ConfigDict(extra="forbid")

    external_lead_id: ExternalId = Field(description="The lead's id in your system.")
    external_message_id: ExternalId = Field(
        description="Your system's id for this message. Sending the same id again changes "
        "nothing and answers `duplicate: true`."
    )
    text: str = Field(
        min_length=1,
        max_length=MAX_TEXT,
        description="What the lead saw: the text, or a template's rendered text.",
    )
    template: Name | None = Field(None, description="The template's name, if it was one.")
    sent_at: AwareDatetime | None = Field(
        None, description="When it was sent, with a time zone. Defaults to now."
    )
    display_name: Name | None = Field(
        None, description="The lead's name, used only if Wingman doesn't have one yet."
    )

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("the text can't be blank")
        return value


class Stored(BaseModel):
    lead_id: int = Field(description="Wingman's id for the lead.")
    message_id: int = Field(description="Wingman's id for the message.")
    duplicate: bool = Field(description="True when this message id was already stored.")


_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorBody, "description": "Missing or wrong API key."},
    409: {"model": ErrorBody, "description": "The message id is already used differently."},
    422: {"model": ErrorBody, "description": "The body is not valid."},
}

router = APIRouter(prefix=PREFIX)


@router.post(
    "/messages/inbound",
    response_model=Stored,
    responses=_ERRORS,
    summary="Pass in a message a lead sent",
    description="Stores the message on the lead (created on first contact) and schedules a "
    "draft once the lead stops typing. A new message supersedes a draft still waiting.",
)
def inbound(message: InboundMessage, request: Request) -> Stored:
    deps = request.app.state.deps
    caller = request.state.api_key
    if message.kind == "text":
        kind, body = "text", message.body
    else:
        kind, body = "other", f"[{message.label or 'message'}]"
    with deps.session_factory() as session:
        result = _store(
            session,
            caller.workspace_id,
            "in",
            message.external_lead_id,
            message.external_message_id,
            lambda: _receive(deps, session, message, kind, body, caller),
        )
    log.info("API: inbound message for lead %d (duplicate: %s)", result.lead_id, result.duplicate)
    return Stored(**vars(result))


def _receive(
    deps,
    session: Session,
    message: InboundMessage,
    kind: str,
    body: str | None,
    caller: api_keys.Caller,
):
    k = deps.knowledge_for(caller.workspace_id)
    result = deps.core_for(caller.workspace_id).receive_inbound(
        session,
        channel=CHANNEL,
        external_lead_id=message.external_lead_id,
        external_message_id=message.external_message_id,
        kind=kind,
        body=body,
        received_at=_at(message.sent_at, deps.clock()),
        display_name=message.display_name or None,
    )
    if not result.duplicate:
        # The draft answering it is spend of the key that passed it in (BW-85).
        get_in_workspace(
            session, Message, result.message_id, caller.workspace_id
        ).api_key_id = caller.id
        # With no knowledge yet, no ad is listed for any offering.
        if k is not None:
            lead_offerings.from_ad(
                session, result.lead_id, message.ad_id, k, deps.clock(), caller.workspace_id
            )
    return result


@router.post(
    "/messages/outbound",
    response_model=Stored,
    responses=_ERRORS,
    summary="Record a message your system sent itself",
    description="Stores the message on the lead and counts it as the owner replying: a draft "
    "waiting for the owner is closed as replied, and no draft is written for what the lead "
    "said before it. Nothing is sent.",
)
def outbound(message: OutboundMessage, request: Request) -> Stored:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        result = _store(
            session,
            workspace_of(request),
            "out",
            message.external_lead_id,
            message.external_message_id,
            lambda: deps.core_for(workspace_of(request)).record_outbound(
                session,
                channel=CHANNEL,
                external_lead_id=message.external_lead_id,
                external_message_id=message.external_message_id,
                text=message.text,
                template=message.template or None,
                sent_at=_at(message.sent_at, deps.clock()),
                display_name=message.display_name or None,
            ),
        )
    log.info("API: outbound record for lead %d (duplicate: %s)", result.lead_id, result.duplicate)
    return Stored(**vars(result))


class StatusReport(BaseModel):
    """How far a reply Wingman handed your system got."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["sent", "delivered", "read", "failed"] = Field(
        description="Statuses only move forward (sent → delivered → read); `failed` always wins."
    )
    at: AwareDatetime | None = Field(None, description="When it happened. Defaults to now.")
    error_code: int | None = Field(
        None,
        description="For `failed`: the error code, ideally Meta's own (e.g. 131026), so the owner "
        "sees what it means.",
    )
    error: str | None = Field(None, max_length=500, description="For `failed`: the error text.")


class StatusNow(BaseModel):
    message_id: int | None = Field(
        description="Wingman's id for the message; null when it isn't stored yet (the report "
        "waits up to an hour for it)."
    )
    delivery_status: str | None = Field(description="The message's status after this report.")


@router.post(
    "/messages/{ref}/status",
    response_model=StatusNow,
    responses={
        **_ERRORS,
        404: {"model": ErrorBody, "description": "No reply with that id was handed over."},
    },
    summary="Report how far a reply got",
    description="`ref` is Wingman's message id, or your system's id with `?by=external_id` "
    "(the `message_id` your relay endpoint answered). A failure puts the lead back in the "
    "owner's waiting list and alerts them once.",
)
def report_status(
    ref: str,
    report: StatusReport,
    request: Request,
    by: Literal["wingman_id", "external_id"] = "wingman_id",
) -> StatusNow:
    deps = request.app.state.deps
    now = deps.clock()
    k = deps.knowledge_for(workspace_of(request))
    with deps.session_factory() as session:
        if by == "wingman_id":
            message = session.scalar(
                for_workspace(select(Message), Message, workspace_of(request)).where(
                    Message.id == (int(ref) if ref.isdigit() else -1),
                    Message.channel == CHANNEL,
                    Message.direction == "out",
                )
            )
            if message is None or message.external_id is None:
                raise ApiError(
                    404,
                    "unknown_message",
                    "No reply with this id was handed to your system. Use ?by=external_id for "
                    "your own message id.",
                )
            external_id = message.external_id
        else:
            external_id = ref
        try:
            failed = record_status(
                session,
                channel=CHANNEL,
                external_message_id=external_id,
                status=report.status,
                at=_at(report.at, now),
                received_at=now,
                error_code=report.error_code,
                error=report.error,
                workspace_id=workspace_of(request),
            )
            failure = None
            if failed is not None:
                failure = handle_failure(
                    session, failed, now=now, knowledge_version=k.version if k else ""
                )
            session.commit()
        except Exception as error:
            session.rollback()
            log.error("API: storing a status failed (%s)", type(error).__name__)
            raise ApiError(
                500, "storage_failed", "Wingman couldn't store this report. Try again."
            ) from None
        current = session.execute(
            for_workspace(
                select(Message.id, Message.delivery_status), Message, workspace_of(request)
            ).where(
                Message.channel == CHANNEL,
                Message.external_id == external_id,
                Message.direction == "out",
            )
        ).first()
    if failure is not None:
        # After the commit, and never a reason to answer an error: the status is stored.
        alert(deps.notifier_for(workspace_of(request)), deps.settings.public_base_url, [failure])
    log.info("API: status '%s' reported", report.status)
    return StatusNow(
        message_id=current.id if current else None,
        delivery_status=current.delivery_status if current else None,
    )


class LeadEventIn(BaseModel):
    """Something that happened to a lead in your system."""

    model_config = ConfigDict(extra="forbid")

    external_lead_id: ExternalId = Field(
        description="The lead's id in your system: the same id used for their messages."
    )
    external_event_id: ExternalId = Field(
        description="Your system's id for this event. Sending the same id again changes nothing "
        "and answers `duplicate: true`."
    )
    event: ExternalId = Field(
        description="`payment_received`, `cancelled`, or one of your own events listed under "
        "`events` in path.yaml, spelled exactly as there.",
    )
    occurred_at: AwareDatetime = Field(description="When it happened, with a time zone.")
    data: dict[str, Any] | None = Field(
        None,
        description=f"Optional details, such as an amount or a ticket code: a JSON object of up "
        f"to {MAX_EVENT_DATA} bytes.",
    )

    @field_validator("data")
    @classmethod
    def _small(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None:
            size = len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())
            if size > MAX_EVENT_DATA:
                raise ValueError(f"data can be at most {MAX_EVENT_DATA} bytes as JSON")
        return value


class EventStored(BaseModel):
    lead_id: int = Field(description="Wingman's id for the lead.")
    event_id: int = Field(description="Wingman's id for the event.")
    duplicate: bool = Field(description="True when this event id was already stored.")


@router.post(
    "/leads/events",
    dependencies=[needs("knowledge")],
    response_model=EventStored,
    responses={
        **_ERRORS,
        404: {
            "model": ErrorBody,
            "description": "`lead_not_found`: Wingman never heard from this lead. Safe to ignore.",
        },
        409: {"model": ErrorBody, "description": "The event id is already used differently."},
        422: {
            "model": ErrorBody,
            "description": "The body is not valid, or `unknown_event`: the event is neither "
            "built-in nor listed under `events` in path.yaml.",
        },
    },
    summary="Tell Wingman something happened to a lead",
    description="Records the event on the lead and shows it in the chat's info panel. A stage "
    "of path.yaml that starts on it moves the lead on (applied in `occurred_at` order; a "
    "repeated `external_event_id` moves nothing). A `payment_received` or `cancelled` "
    "supersedes a draft waiting for the lead, which is drafted again knowing it.",
)
def lead_event(body: LeadEventIn, request: Request) -> EventStored:
    deps = request.app.state.deps
    path = holder_of(request).current.path
    known = {*SYSTEM_EVENTS, *(path.events if path else [])}
    if body.event not in known:
        raise ApiError(
            422,
            "unknown_event",
            f"'{body.event}' is not an event Wingman knows: send payment_received, cancelled, or "
            "an event listed under events in path.yaml.",
        )
    with deps.session_factory() as session:
        lead_id = session.scalar(
            for_workspace(select(Lead.id), Lead, workspace_of(request)).where(
                Lead.channel == CHANNEL, Lead.external_id == body.external_lead_id
            )
        )
        # Locked (SQLite too), as publishing a draft does: a waiting draft may be superseded
        # and drafted again (BW-93).
        lead = (
            template_sends.lock_lead(session, lead_id, workspace_of(request))
            if lead_id is not None
            else None
        )
        if lead is None:
            raise ApiError(
                404,
                "lead_not_found",
                "Wingman has no lead with this external_lead_id: it never had a message from "
                "them. Safe to ignore.",
            )
        stored = _stored_event(session, workspace_of(request), body.external_event_id)
        duplicate = stored is not None
        if stored is None:
            row = LeadEvent(
                workspace_id=lead.workspace_id,
                lead_id=lead_id,
                external_id=body.external_event_id,
                event=body.event,
                occurred_at=body.occurred_at.astimezone(UTC),
                data=body.data,
            )
            session.add(row)
            try:
                if body.event in redraft.EVENTS:
                    # In the same commit as the event, so a retry never misses it.
                    session.flush()
                    redraft.waiting(session, lead, deps.clock())
                session.commit()
                stored = row
            except IntegrityError:
                # A concurrent request stored this id first.
                session.rollback()
                stored = _stored_event(session, workspace_of(request), body.external_event_id)
                duplicate = True
                if stored is None:
                    log.error("API: storing a lead event failed (IntegrityError)")
                    raise ApiError(
                        500, "storage_failed", "Wingman couldn't store this event. Try again."
                    ) from None
            except Exception as error:
                session.rollback()
                log.error("API: storing a lead event failed (%s)", type(error).__name__)
                raise ApiError(
                    500, "storage_failed", "Wingman couldn't store this event. Try again."
                ) from None
        if stored.lead_id != lead_id or stored.event != body.event:
            raise ApiError(
                409,
                "event_id_conflict",
                "This external_event_id is already stored for another lead or another event. "
                "Each event needs its own id.",
            )
        result = EventStored(lead_id=lead_id, event_id=stored.id, duplicate=duplicate)
    log.info("API: lead event '%s' (duplicate: %s)", body.event, duplicate)
    return result


class LeadOutcomeIn(BaseModel):
    """How a step a person does (a call) went, recorded in your system."""

    model_config = ConfigDict(extra="forbid")

    external_lead_id: ExternalId = Field(
        description="The lead's id in your system: the same id used for their messages."
    )
    external_outcome_id: ExternalId = Field(
        description="Your system's id for this outcome. Sending the same id again changes "
        "nothing and answers `duplicate: true`."
    )
    outcome: Literal["converted", "maybe", "not_interested", "no_answer"] = Field(
        description="`converted` moves the lead on along path.yaml (as `outcome_positive`); "
        "`not_interested` closes it as lost; `maybe` and `no_answer` keep it where it is."
    )
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] = Field(
        "", description="Why, in a few words."
    )


class OutcomeStored(BaseModel):
    lead_id: int = Field(description="Wingman's id for the lead.")
    outcome_id: int = Field(description="Wingman's id for the outcome.")
    duplicate: bool = Field(description="True when this outcome id was already stored.")
    stage: str | None = Field(description="The lead's stage after it.")


@router.post(
    "/leads/outcomes",
    dependencies=[needs("knowledge")],
    response_model=OutcomeStored,
    responses={
        **_ERRORS,
        404: {
            "model": ErrorBody,
            "description": "`lead_not_found`: Wingman never heard from this lead. Safe to ignore.",
        },
        409: {"model": ErrorBody, "description": "The outcome id is already used differently."},
    },
    summary="Record how a call went",
    description="Records the outcome on the lead, as Converted / Maybe / Not interested / No "
    "answer on the Desk's brief does, and sends `lead.outcome_recorded`. A draft waiting for "
    "the lead is superseded and drafted again knowing it.",
)
def lead_outcome(body: LeadOutcomeIn, request: Request) -> OutcomeStored:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead = session.scalar(
            for_workspace(select(Lead), Lead, workspace_of(request))
            .where(Lead.channel == CHANNEL, Lead.external_id == body.external_lead_id)
            .with_for_update()
        )
        if lead is None:
            raise ApiError(
                404,
                "lead_not_found",
                "Wingman has no lead with this external_lead_id: it never had a message from "
                "them. Safe to ignore.",
            )
        stored = _stored_outcome(session, workspace_of(request), body.external_outcome_id)
        duplicate = stored is not None
        if stored is None:
            try:
                stored = outcomes.record(
                    session,
                    lead,
                    body.outcome,
                    body.reason,
                    "api",
                    holder_of(request).current,
                    deps.clock(),
                    external_id=body.external_outcome_id,
                )
                session.commit()
            except IntegrityError:
                # A concurrent request stored this id first.
                session.rollback()
                stored = _stored_outcome(session, workspace_of(request), body.external_outcome_id)
                duplicate = True
                if stored is None:
                    log.error("API: storing an outcome failed (IntegrityError)")
                    raise ApiError(
                        500, "storage_failed", "Wingman couldn't store this outcome. Try again."
                    ) from None
            except Exception as error:
                session.rollback()
                log.error("API: storing an outcome failed (%s)", type(error).__name__)
                raise ApiError(
                    500, "storage_failed", "Wingman couldn't store this outcome. Try again."
                ) from None
        if stored.lead_id != lead.id or stored.outcome != body.outcome:
            raise ApiError(
                409,
                "outcome_id_conflict",
                "This external_outcome_id is already stored for another lead or another "
                "outcome. Each outcome needs its own id.",
            )
        session.refresh(lead)
        result = OutcomeStored(
            lead_id=lead.id, outcome_id=stored.id, duplicate=duplicate, stage=lead.stage
        )
    log.info("API: outcome '%s' (duplicate: %s)", body.outcome, duplicate)
    return result


class TemplateSendIn(BaseModel):
    """A template for Wingman to send a lead on its own WhatsApp number."""

    model_config = ConfigDict(extra="forbid")

    lead_id: int = Field(description="Wingman's lead id, as `GET /api/leads` gives it.")
    external_send_id: ExternalId = Field(
        description="Your system's id for this send. Sending the same id again sends nothing "
        "and answers `duplicate: true`."
    )
    template: ExternalId = Field(description="An approved template's name in templates.yaml.")
    values: dict[str, Annotated[str, StringConstraints(max_length=1000)]] = Field(
        default_factory=dict,
        description="Values for the template's variables, by `<part> <key>` (`body 1`, "
        "`header 1`, `button 1 1`). Any you leave out is filled from its source in "
        "templates.yaml (the lead's name, its offering); a `given` one must be sent.",
    )


class TemplateSent(BaseModel):
    lead_id: int
    send_id: int = Field(description="Wingman's id for the send.")
    message_id: int | None = Field(
        description="Wingman's id for the message sent; null when the first try's outcome was "
        "unclear (WhatsApp didn't answer, so it may or may not have reached the lead)."
    )
    duplicate: bool


@router.post(
    "/leads/templates",
    dependencies=[needs("knowledge")],
    response_model=TemplateSent,
    responses={
        **_ERRORS,
        404: {"model": ErrorBody, "description": "`lead_not_found`."},
        409: {
            "model": ErrorBody,
            "description": "`relay_lead`: this lead writes through your system, which sends "
            "its templates. `send_id_conflict`: the id is already used for another send.",
        },
        502: {
            "model": ErrorBody,
            "description": "`send_failed`: WhatsApp didn't take it, or didn't answer. When it "
            "didn't answer the id is kept: sending it again sends nothing (it may have arrived).",
        },
    },
    summary="Send a template",
    description="Sends an approved template to a lead on Wingman's own WhatsApp number, after "
    "the 24-hour window too. A template with an image, video or document header is sent with "
    "the file its `header_media` link in templates.yaml points at. `template_not_approved`, "
    "`missing_header_media` (that link isn't set) or `missing_value` (422) send nothing.",
)
def send_template(body: TemplateSendIn, request: Request) -> TemplateSent:
    deps = request.app.state.deps
    k = holder_of(request).current
    now = deps.clock()
    with deps.session_factory() as session:
        lead = template_sends.lock_lead(session, body.lead_id, workspace_of(request))
        if lead is None:
            raise ApiError(404, "lead_not_found", "Wingman has no lead with this lead_id.")
        stored = _stored_send(session, workspace_of(request), body.external_send_id)
        if stored is not None:
            if stored.lead_id != lead.id or stored.template != body.template:
                raise ApiError(
                    409,
                    "send_id_conflict",
                    "This external_send_id is already used for another lead or template.",
                )
            return TemplateSent(
                lead_id=lead.id, send_id=stored.id, message_id=stored.message_id, duplicate=True
            )
        if lead.channel in template_sends.NOT_SENDING:
            raise ApiError(
                409,
                "relay_lead",
                "This lead writes through your own system, which sends its templates. Wingman "
                "tells it when the lead reaches a stage (lead.stage_changed).",
            )
        template = template_sends.pick(k, body.template)
        if template is None:
            raise ApiError(422, "template_not_approved", "No approved template with this name.")
        gap = template_sends.media_gap(template)
        if gap is not None:
            raise ApiError(422, "missing_header_media", gap)
        link = lead_offerings.current(session, lead.id, k, lead.workspace_id)
        values = template_sends.fill(template, lead, link.offering if link else None, k)
        values |= template_sends.clean(template, {**values, **body.values})
        # The id is reserved before anything is sent: another request with it (for another
        # lead, whose lock doesn't stop this one) waits for it and sends nothing.
        row = TemplateSend(
            workspace_id=lead.workspace_id,
            lead_id=lead.id,
            template=template.name,
            language=template.language,
            source="api",
            status="unclear",
            proposed=values,
            values=values,
            external_id=body.external_send_id,
            created_at=now,
            decided_at=now,
            decided_by="api",
        )
        session.add(row)
        try:
            session.flush()
        except IntegrityError:
            session.rollback()
            raise ApiError(
                409,
                "send_id_conflict",
                "This external_send_id is being used by another send. Send it again to see "
                "how that one went.",
            ) from None
        try:
            message_id = template_sends.send(
                session,
                deps.core_for(lead.workspace_id),
                lead,
                template,
                values,
                sender="api",
                now=now,
            )
        except template_sends.CantSend as error:
            session.rollback()
            raise ApiError(422, "missing_value", str(error)) from None
        except ChannelError as error:
            if error.reason in UNKNOWN_OUTCOMES:
                # It may have reached the lead: the reserved id stays taken (never released,
                # not even for a moment), so sending it again sends nothing. The channel is
                # called before anything else is stored, so the reservation is all there is.
                row.send_error = str(error)
                session.commit()
            else:
                session.rollback()
            raise ApiError(502, "send_failed", str(error)) from None
        row.status = "sent"
        row.message_id = message_id
        template_sends.retire(session, lead.id, template.name, now, lead.workspace_id)
        session.commit()
        result = TemplateSent(
            lead_id=lead.id, send_id=row.id, message_id=message_id, duplicate=False
        )
    log.info("API: template sent")
    return result


class ConversionIn(BaseModel):
    """A lead converted on a confirmation sent some other way (not through Wingman, and not
    reported with `POST /api/messages/outbound`)."""

    model_config = ConfigDict(extra="forbid")

    lead_id: int | None = Field(
        None, description="Wingman's lead id, as `GET /api/leads` gives it. Or:"
    )
    external_lead_id: ExternalId | None = Field(
        None,
        description="The lead's id in your system, for a lead that writes through it: the same "
        "id used for its messages. Give this or `lead_id`, not both.",
    )

    @model_validator(mode="after")
    def _one_lead(self) -> "ConversionIn":
        if (self.lead_id is None) == (self.external_lead_id is None):
            raise ValueError("give either lead_id or external_lead_id")
        return self


class ConversionStored(BaseModel):
    lead_id: int = Field(description="Wingman's id for the lead.")
    conversion_id: int = Field(description="Wingman's id for the conversion.")
    offering_id: str | None = Field(
        description="The offering it converted for: the lead's offering now (null without one)."
    )
    duplicate: bool = Field(
        description="True when the lead had already converted for this offering (marked, or its "
        "confirmation template was sent): nothing changed."
    )


@router.post(
    "/leads/conversions",
    dependencies=[needs("knowledge")],
    response_model=ConversionStored,
    responses={
        **_ERRORS,
        404: {"model": ErrorBody, "description": "`lead_not_found`."},
    },
    summary="Mark a lead converted",
    description="For a confirmation sent some other way: marks the lead converted for its "
    "offering, as Mark converted on the Desk does, and sends `lead.converted`. A lead converts "
    "by itself when path.yaml's confirmation template is sent through Wingman or reported with "
    "`POST /api/messages/outbound`. Once per lead and offering: marking it again changes nothing "
    "and answers `duplicate: true`.",
)
def mark_converted(body: ConversionIn, request: Request) -> ConversionStored:
    deps = request.app.state.deps
    k = holder_of(request).current
    with deps.session_factory() as session:
        lead_id = body.lead_id
        if lead_id is None:
            lead_id = session.scalar(
                for_workspace(select(Lead.id), Lead, workspace_of(request)).where(
                    Lead.channel == CHANNEL, Lead.external_id == body.external_lead_id
                )
            )
        lead = (
            template_sends.lock_lead(session, lead_id, workspace_of(request))
            if lead_id is not None
            else None
        )
        if lead is None:
            raise ApiError(404, "lead_not_found", "Wingman has no such lead.")
        row, duplicate = conversions.mark(session, lead, k, "api", deps.clock())
        session.commit()
        result = ConversionStored(
            lead_id=lead.id,
            conversion_id=row.id,
            offering_id=row.offering_id or None,
            duplicate=duplicate,
        )
    log.info("API: lead marked converted (duplicate: %s)", duplicate)
    return result


def _stored_send(session: Session, workspace_id: int, external_id: str) -> TemplateSend | None:
    return session.scalar(
        for_workspace(select(TemplateSend), TemplateSend, workspace_id).where(
            TemplateSend.external_id == external_id
        )
    )


def _stored_outcome(session: Session, workspace_id: int, external_id: str) -> LeadOutcome | None:
    return session.scalar(
        for_workspace(select(LeadOutcome), LeadOutcome, workspace_id).where(
            LeadOutcome.external_id == external_id
        )
    )


def _stored_event(session: Session, workspace_id: int, external_id: str) -> LeadEvent | None:
    return session.scalar(
        for_workspace(select(LeadEvent), LeadEvent, workspace_id).where(
            LeadEvent.external_id == external_id
        )
    )


def install(app: FastAPI) -> None:
    """Mount the API on `app`. Calls need a live API key (`core/api_keys.py`); with none made
    yet, every call answers 401. The admin API needs the host's key instead, and neither key
    opens the other's routes."""
    deps = app.state.deps
    secret = deps.settings.wingman_api_key
    admin_key = deps.settings.wingman_admin_key
    with deps.session_factory() as session:
        api_keys.sync_env_key(
            session, secret.get_secret_value() if secret is not None else None, deps.clock()
        )
    engine = deps.session_factory.kw["bind"]

    @app.middleware("http")
    async def require_api_key(request: Request, call_next) -> Response:
        if not _is_api(request):
            return await call_next(request)
        given = _bearer(request)
        is_admin = admin_key is not None and secrets.compare_digest(
            given.encode(), admin_key.get_secret_value().encode()
        )
        if _under(request, ADMIN_PREFIX):
            if admin_key is None:
                return _error(ApiError(404, "not_found", "There is no such API route."))
            if not is_admin:
                return _error(admin_only())
            # What the admin routes check: no other way in sets it.
            request.state.admin = True
            return await call_next(request)
        caller = None
        if given and not is_admin:
            # A database read: off the event loop.
            caller = await run_in_threadpool(_find_key, deps.session_factory, given)
        if caller is None:
            return _error(
                ApiError(
                    401,
                    "unauthorized",
                    "Missing, wrong or revoked API key. Send it as 'Authorization: Bearer <key>', "
                    "with a key made on Wingman's Settings page.",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            )
        if caller.suspended:
            return _error(
                ApiError(
                    403,
                    "workspace_suspended",
                    "This workspace is suspended, so its keys open nothing until it is resumed. "
                    "Its data is kept.",
                )
            )
        # For the routes: who is calling and in which workspace, and to record what the call
        # causes (spend, changes).
        request.state.api_key = caller
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            await run_in_threadpool(
                _record,
                engine,
                caller,
                method=request.method,
                route=getattr(request.scope.get("route"), "path", None),
                status=status,
                duration_ms=round((time.perf_counter() - started) * 1000),
                at=deps.clock(),
            )

    document = _openapi()

    @app.get(f"{PREFIX}/openapi.json", include_in_schema=False)
    def openapi() -> dict:
        return document

    for part in _routers():
        app.include_router(part)
    app.add_exception_handler(ApiError, lambda request, exc: _error(exc))
    app.add_exception_handler(RequestValidationError, _invalid)
    app.add_exception_handler(StarletteHTTPException, _http_error)


def _find_key(factory, secret: str) -> api_keys.Caller | None:
    with factory() as session:
        return api_keys.find(session, secret)


def _record(engine, caller: api_keys.Caller, **call) -> None:
    """Record the call; a failure to record is logged (its type only) and never changes the
    answer the caller gets."""
    try:
        api_keys.record_call(engine, caller.id, workspace_id=caller.workspace_id, **call)
    except Exception as error:
        log.error("API: recording a call failed (%s)", type(error).__name__)


def _store(
    session: Session,
    workspace_id: int,
    direction: str,
    external_lead_id: str,
    external_message_id: str,
    store,
) -> InboundResult:
    """Run `store` in one transaction. A message id already stored must be the same message
    (same lead, same direction), else 409 before anything is written."""
    try:
        stored = session.execute(
            for_workspace(select(Message.direction, Lead.external_id), Message, workspace_id)
            .join(Lead, Lead.id == Message.lead_id)
            .where(Message.channel == CHANNEL, Message.external_id == external_message_id)
        ).first()
        if stored is not None and (
            stored.direction != direction or stored.external_id != external_lead_id
        ):
            raise _conflict()
        result = store()
        if result.duplicate:
            # Again under the lead's lock: a concurrent request may have stored this id between
            # the check above and now (on Postgres both can pass it).
            stored = session.execute(
                for_workspace(select(Message.direction, Lead.external_id), Message, workspace_id)
                .join(Lead, Lead.id == Message.lead_id)
                .where(Message.id == result.message_id)
            ).one()
            if stored.direction != direction or stored.external_id != external_lead_id:
                raise _conflict()
        session.commit()
        return result
    except ApiError:
        session.rollback()
        raise
    except IntegrityError:
        session.rollback()
        # A concurrent request for another lead stored this id first (each held its own lead's
        # lock, so both passed the checks): the unique (channel, external_id) refused this one.
        stored = session.execute(
            for_workspace(select(Message.direction, Lead.external_id), Message, workspace_id)
            .join(Lead, Lead.id == Message.lead_id)
            .where(Message.channel == CHANNEL, Message.external_id == external_message_id)
        ).first()
        if stored is not None and (
            stored.direction != direction or stored.external_id != external_lead_id
        ):
            raise _conflict() from None
        log.error("API: storing failed (IntegrityError)")
        raise ApiError(
            500, "storage_failed", "Wingman couldn't store this message. Try again."
        ) from None
    except Exception as error:
        session.rollback()
        # Only the type: a database error's text can carry the message being stored.
        log.error("API: storing failed (%s)", type(error).__name__)
        raise ApiError(
            500, "storage_failed", "Wingman couldn't store this message. Try again."
        ) from None


def _conflict() -> ApiError:
    return ApiError(
        409,
        "message_id_conflict",
        "This external_message_id is already stored for another lead or as a message in the "
        "other direction. Each message needs its own id.",
    )


def _at(sent_at: datetime | None, now: datetime) -> datetime:
    """The message's own time, but never later than now (a clock ahead would delay drafting)."""
    if sent_at is None:
        return now
    return min(sent_at.astimezone(UTC), now)


def admin_only() -> ApiError:
    return ApiError(
        401,
        "unauthorized",
        "The admin API needs the host's admin key (WINGMAN_ADMIN_KEY), sent as "
        "'Authorization: Bearer <key>'. A workspace's API key doesn't open it.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _is_api(request: Request) -> bool:
    return _under(request, PREFIX)


def _under(request: Request, prefix: str) -> bool:
    """Whether the request is for `prefix` or below, judged on the path inside this app: mounted
    under a prefix of its own (`root_path`, e.g. /wingman), the full path starts with that."""
    path = request.scope.get("path", "")
    root = request.scope.get("root_path", "")
    if root and path.startswith(root):
        path = path[len(root) :]
    return path == prefix or path.startswith(f"{prefix}/")


def _bearer(request: Request) -> str:
    """The key sent as `Authorization: Bearer <key>`, or ""."""
    scheme, _, given = request.headers.get("Authorization", "").partition(" ")
    return given.strip() if scheme.lower() == "bearer" else ""


def _error(error: ApiError, problems: list[dict[str, str]] | None = None) -> JSONResponse:
    detail: dict[str, Any] = {"code": error.code, "message": error.message, **error.extra}
    if problems is not None:
        detail["problems"] = problems
    return JSONResponse({"error": detail}, status_code=error.status, headers=error.headers)


async def _invalid(request: Request, exc: RequestValidationError) -> Response:
    if not _is_api(request):
        return await request_validation_exception_handler(request, exc)
    problems = [
        {"field": _field(e.get("loc", ())), "problem": str(e.get("msg", "is not valid"))}
        for e in exc.errors()
    ]
    summary = "; ".join(f"{p['field']}: {p['problem']}" for p in problems)
    return _error(
        ApiError(422, "invalid_request", f"The request is not valid. {summary}"), problems
    )


def _field(loc: tuple | list) -> str:
    """`("body", "sent_at")` → `sent_at`; the whole body (e.g. unreadable JSON) → `(body)`."""
    parts = [str(part) for part in loc]
    if parts and parts[0] == "body":
        parts = parts[1:]
    # JSON decoding errors name a character position, not a field.
    if not parts or parts[0].isdigit():
        return "(body)"
    return ".".join(parts)


async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
    if not _is_api(request):
        return await http_exception_handler(request, exc)
    codes = {404: "not_found", 405: "method_not_allowed"}
    message = {404: "There is no such API route.", 405: "That method isn't allowed here."}
    return _error(
        ApiError(
            exc.status_code,
            codes.get(exc.status_code, "error"),
            message.get(exc.status_code, str(exc.detail)),
        )
    )


def _routers() -> list[APIRouter]:
    """Every router of the API: installed on the app and documented, from this one list."""
    return [
        router,
        _approvals(),
        _leads(),
        _usage(),
        _lead_actions(),
        _knowledge(),
        _offerings(),
        _setup(),
        _settings(),
        _integration(),
        *_metrics(),
        _admin(),
    ]


def _approvals() -> APIRouter:
    # Imported here: the approval routes use this module's errors and constants.
    from wingman_leads.web.approvals import router as approvals

    return approvals


def _leads() -> APIRouter:
    # Imported here for the same reason.
    from wingman_leads.web.leads_api import router as leads

    return leads


def _usage() -> APIRouter:
    # Imported here for the same reason.
    from wingman_leads.web.usage_api import router as usage

    return usage


def _lead_actions() -> APIRouter:
    # Imported here for the same reason.
    from wingman_leads.web.lead_actions_api import router as lead_actions

    return lead_actions


def _knowledge() -> APIRouter:
    # Imported here for the same reason.
    from wingman_leads.web.knowledge_api import router as knowledge

    return knowledge


def _offerings() -> APIRouter:
    # Imported here for the same reason.
    from wingman_leads.web.offerings_api import router as offerings

    return offerings


def _setup() -> APIRouter:
    # Imported here for the same reason.
    from wingman_leads.web.setup_api import router as setup

    return setup


def _settings() -> APIRouter:
    # Imported here for the same reason.
    from wingman_leads.web.settings_api import router as settings

    return settings


def _integration() -> APIRouter:
    # Imported here for the same reason.
    from wingman_leads.web.integration_api import router as integration

    return integration


def _metrics() -> list[APIRouter]:
    # Imported here for the same reason.
    from wingman_leads.web.metrics_api import deliveries, metrics

    return [metrics, deliveries]


def _admin() -> APIRouter:
    # Imported here for the same reason.
    from wingman_leads.web.admin_api import router as admin

    return admin


def _openapi() -> dict:
    document = get_openapi(
        title="Wingman messaging API",
        version="1",
        description=__doc__,
        routes=[route for part in _routers() for route in part.routes],
    )
    document.setdefault("components", {})["securitySchemes"] = {
        "apiKey": {
            "type": "http",
            "scheme": "bearer",
            "description": "An API key made on the Settings page (or WINGMAN_API_KEY).",
        },
        "adminKey": {
            "type": "http",
            "scheme": "bearer",
            "description": "The host's admin key (WINGMAN_ADMIN_KEY), for /api/admin only.",
        },
    }
    document["security"] = [{"apiKey": []}]
    _describe_workspaces(document)
    document["webhooks"] = _webhooks()
    # Imported here: api_docs is only needed to build the document.
    from wingman_leads.web import api_docs

    return api_docs.finish(document)


def _describe_workspaces(document: dict) -> None:
    """What every route answers because of workspaces, said once here: the admin routes' own key;
    403 for a suspended workspace on the others, and 409 on those with `needs`."""

    def add(responses: dict, status: str, description: str) -> None:
        if status in responses:
            responses[status]["description"] += f" {description}"
            return
        schema = {"$ref": "#/components/schemas/ErrorBody"}
        responses[status] = {
            "description": description,
            "content": {"application/json": {"schema": schema}},
        }

    for part in _routers():
        for route in part.routes:
            for method in route.methods:
                operation = document["paths"][route.path][method.lower()]
                if route.path.startswith(ADMIN_PREFIX):
                    operation["security"] = [{"adminKey": []}]
                    continue
                add(operation["responses"], "403", "`workspace_suspended`: the host suspended it.")
                parts = [
                    name
                    for dependency in route.dependencies
                    for name in getattr(dependency.dependency, "needs", ())
                ]
                if "knowledge" in parts:
                    add(
                        operation["responses"],
                        "409",
                        "`knowledge_not_ready` (with `problems`): the workspace's knowledge "
                        "doesn't load or doesn't pass its checks.",
                    )
                missing = [name for name in parts if name != "knowledge"]
                if missing:
                    add(
                        operation["responses"],
                        "409",
                        "`not_ready` (with `missing`): the key's workspace has no "
                        f"{' or '.join(missing)} yet.",
                    )


# The events Wingman posts to a workspace's EVENTS_URL (see core/events.py), described for the
# receiver.
_EVENT_TYPES = {
    "lead.created": "A lead Wingman hadn't seen before. `data` is empty.",
    "message.received": "A lead's message was stored. `data.message`.",
    "message.sent": (
        "A reply was stored: sent by Wingman (`sender` assistant), the owner, or reported by "
        "your system (`api`). `data.message`, with the draft it carried and the tap "
        "`buttons` sent under it (null for none)."
    ),
    "message.status_changed": (
        "A reply's delivery status moved forward. `data.message`, `status`, `error_code`, "
        "`error`, `at`."
    ),
    "draft.needs_approval": (
        "A draft is waiting for a person. `data.draft`: reply, its tap `buttons` from the "
        "cited FAQ (null for none), categories, why it needs a person, failed checks."
    ),
    "lead.insight": (
        "Wingman noticed something new about the lead, or a signal changed strength. "
        "`data.signal`: type (a signal id from signals.yaml; without it interested, "
        "ready_to_book, objection, not_interested, asked_for_a_person, wants_a_call), strength "
        "(weak, clear), kind (one of that signal's kinds, such as price for an objection, or "
        "null), objection (the kind of an objection, else null; kept for older systems), the "
        "lead's own words as `quote` and the `message_id` they are in; `data.previous`: the "
        "strength, kind and objection before, or null."
    ),
    "lead.interest_changed": (
        "How interested the lead looks changed (warm, cool or cold), as the interest rules in "
        "rules.yaml work it out from its signals. `data.interest`: level, reasons (the matching "
        "rules' reasons, in plain words), rules_version, at; `data.previous`: the level and "
        "reasons before, or null the first time. Interest only orders leads; every lead still "
        "gets a reply."
    ),
    "lead.stage_changed": (
        "The lead entered a stage of path.yaml. `data.stage`: `id`, `reason` (what moved it), "
        "`entered_at` (when that happened); `previous`: `id`, or null for its first stage. A "
        "lead that skips stages gets one event per stage it enters."
    ),
    "lead.outcome_recorded": (
        "How a step a person does went (a call), recorded on the Desk or with "
        "`POST /api/leads/outcomes`. `data.outcome`: `outcome` (converted, maybe, not_interested "
        "or no_answer), `reason`, `stage` (the lead's stage then), `source` (desk or api), "
        "`external_id` and `recorded_at`. Converted moves the lead on (a `lead.stage_changed` "
        "follows when path.yaml has a stage for it); not_interested closes it as lost."
    ),
    "lead.converted": (
        "The lead converted: path.yaml's confirmation template was sent to it (by Wingman, or "
        "reported by your system with `POST /api/messages/outbound`), or it was marked converted "
        "on the Desk or with `POST /api/leads/conversions`. Once per lead and offering. "
        "`data.conversion`: `offering_id` (or null when the lead has none), `how` (sent, "
        "reported, desk or api), `message_id` (the confirmation's, for sent and reported) and "
        "`converted_at`."
    ),
    "draft.decided": (
        "A draft left the waiting list: sent, sent_edited, auto_sent, replied_by_owner, "
        "handled_outside, superseded or expired. `data.draft`, with `decided_by`: `desk`, "
        "`auto`, the name given through the approval API, or null when an event closed it."
    ),
    "setup.proposal_ready": (
        "A setup run finished, started on the Setup page or with `POST /api/setup/runs`. "
        "`data.run_id`, `data.proposal_id` (read it at `GET /api/setup/proposals/{id}`; null "
        "when the run failed before proposing), `data.error` (why there is no proposal) and "
        "`data.cost_usd`. `lead` is null."
    ),
    "template.status_changed": (
        "Meta reviewed a submitted template draft, or changed its category. `data.draft_id`, "
        "`name`, `language`, `meta_id`, `status` (`pending`, `approved`, `rejected`, `paused`, "
        "`disabled`), `reason`, `category` and `recategorised`. An approved template is in "
        "templates.yaml by then. `lead` is null."
    ),
    "settings.changed": (
        "How Wingman behaves changed, on the Settings page or through `/api/settings`, or a "
        "workspace's own settings did. "
        "`data.setting` (`category_mode`, `stage_mode`, `drafting`, `reply_wait`, `workspace`), "
        "`data.target` (the category or stage; null otherwise), `data.before` and `data.after` "
        "(for `workspace`, the settings that changed by name, a secret only as a hint), "
        "`data.by` (the key's name, or `dashboard`) and `data.forced` (switched to automatic "
        "before it was ready). `lead` is null."
    ),
    "knowledge.changed": (
        "A new version of the knowledge went live: saved in the editor or through "
        "`PUT /api/knowledge/files/{name}`, reloaded, restored, or the folder changed while "
        "Wingman was down, the offerings at `offerings_url` changed, or your system sent "
        "offerings (`PUT /api/offerings`) or forgot them (`DELETE`). `data.version` (the "
        "knowledge version id drafts record), `data.files` (the files that changed; empty when "
        "only the offerings did) and `data.how` (`save`, `reload`, `restore`, `start`, "
        "`refresh`, `sync` or `sent`). Like every `knowledge.*` event, it is sent only to the "
        "workspace whose knowledge it is. `lead` is null."
    ),
    "knowledge.synced": (
        "With `KNOWLEDGE_REPO` set, the knowledge was synced from a new commit on the repo's "
        "base branch, at start, on Reload or by the poll. `data.commit` (the commit now live) "
        "and `data.version` (the knowledge version it went live as). Sent after "
        "`knowledge.changed` when the files changed too. `lead` is null."
    ),
    "knowledge.draft_changed": (
        "With `KNOWLEDGE_REPO` set, the knowledge draft changed: an edit or restore was "
        "committed to the draft branch, a new live commit rebased it or put it in conflict, or "
        "it was discarded. `data.files` (the files the draft changes), `data.version` (the "
        "version the draft would go live as; null when it doesn't pass or was discarded), "
        "`data.checks` (`passed` or `failed`) and `data.state` (`open`, `conflict` or "
        "`discarded`). No file content. `lead` is null."
    ),
    "knowledge.published": (
        "With `KNOWLEDGE_REPO` set, a pull request Wingman opened on the knowledge repo was "
        "merged on GitHub and its knowledge is live (BW-115); the draft it published is "
        "cleared. `data.pr` (its number), `data.url`, `data.kind` (`draft` for the owner's "
        "draft; `templates_refresh`, `setup_templates`, `setup_path` or `template_submission` "
        "for a change Wingman made itself, BW-116), `data.commit` (the merge commit on the "
        "base branch) and `data.version` (the knowledge version now live). "
        "Sent once per PR. `lead` is null."
    ),
}

_EVENT_SCHEMA = {
    "type": "object",
    "required": ["id", "type", "created_at", "lead", "data"],
    "properties": {
        "id": {"type": "string", "description": "Unique event id; de-duplicate on it."},
        "type": {"type": "string", "enum": list(_EVENT_TYPES)},
        "created_at": {"type": "string", "format": "date-time"},
        "lead": {
            "type": ["object", "null"],
            "description": "The lead it is about; null for `knowledge.changed`, "
            "`knowledge.synced`, `knowledge.draft_changed`, `knowledge.published`, "
            "`setup.proposal_ready`, `template.status_changed` and `settings.changed`.",
            "properties": {
                "id": {"type": "integer", "description": "Wingman's lead id."},
                "channel": {"type": "string", "examples": ["relay", "whatsapp_cloud"]},
                "external_id": {"type": "string", "description": "The channel's lead id."},
                "display_name": {"type": ["string", "null"]},
                "source": {"type": ["string", "null"]},
            },
        },
        "data": {"type": "object"},
    },
}


def _webhooks() -> dict:
    headers = [
        {"name": "X-Wingman-Event", "in": "header", "schema": {"type": "string"}},
        {"name": "X-Wingman-Event-Id", "in": "header", "schema": {"type": "string"}},
        {"name": "X-Wingman-Timestamp", "in": "header", "schema": {"type": "string"}},
        {
            "name": "X-Wingman-Signature-256",
            "in": "header",
            "description": (
                'sha256=<hex HMAC-SHA256 of "<timestamp>.<raw body>" with EVENTS_SECRET>, the '
                "secret of the workspace it is sent for."
            ),
            "schema": {"type": "string"},
        },
    ]
    return {
        name: {
            "post": {
                "summary": name,
                "description": text
                + " Answer 2xx to accept; anything else is retried for 24 hours. Sent only to "
                "the workspace it happened in, at its own address.",
                "parameters": headers,
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": _EVENT_SCHEMA}},
                },
                "responses": {"2XX": {"description": "Accepted."}},
                "security": [],
            }
        }
        for name, text in _EVENT_TYPES.items()
    }
