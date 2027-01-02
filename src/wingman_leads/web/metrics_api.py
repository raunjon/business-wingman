"""Numbers and event deliveries on the messaging API (BW-91).

`GET /api/metrics/conversions` is the Overview's conversations → converted table, with an
optional date filter on when leads were first seen; `GET /api/metrics/overview` is the rest of
the Overview's numbers (the chat counts and "How it's going"), computed by the same code as the
page. `GET /api/events` lists outgoing events (EVENTS_URL) still waiting or dead, so the
business can see whether its webhook receives them, and `POST /api/events/{id}/retry` sends a
dead one again: it goes back in line, before the lead's later waiting events, so the receiver
still sees each lead's events in order. Auth and error shape are the messaging API's
(`web/api.py`).
"""

from datetime import date, datetime, time, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from wingman_leads.core import conversions, event_sender, priority
from wingman_leads.core.stats import PERIODS, overview_numbers
from wingman_leads.core.views import count_chats
from wingman_leads.db.models import Event
from wingman_leads.db.scope import for_workspace, get_in_workspace
from wingman_leads.web.api import PREFIX, ApiError, ErrorBody, holder_of, needs, workspace_of
from wingman_leads.web.leads_page import start_of_day
from wingman_leads.web.overview_page import tile_filters

metrics = APIRouter(prefix=f"{PREFIX}/metrics", dependencies=[needs("knowledge")])
deliveries = APIRouter(prefix=f"{PREFIX}/events")

_AUTH = {401: {"model": ErrorBody, "description": "Missing or wrong API key."}}
DEFAULT_LIMIT = 50
MAX_LIMIT = 200


class FunnelOut(BaseModel):
    offering_id: str | None = Field(description='null for all leads; "" for no offering.')
    label: str
    conversations: int = Field(description="Leads it was about: on it now, or converted for it.")
    converted: int
    small_sample: bool = Field(description=f"Under {conversions.SMALL_SAMPLE} leads.")


class Conversions(BaseModel):
    since: date | None
    until: date | None
    offerings: list[FunnelOut]
    all_leads: FunnelOut


class Chats(BaseModel):
    open: int
    waiting: int = Field(description="A draft is waiting for a person.")
    unanswered: int
    high_priority: int
    new_today: int


class PeriodNumbers(BaseModel):
    new_leads: int
    messages_in: int
    messages_out: int
    median_first_reply_seconds: float | None
    sent_as_drafted: int = Field(description="Sent unedited.")
    edited_then_sent: int
    written_by_owner: int
    sent_automatically: int
    windows_missed: int = Field(description="Reply window closed with no reply.")


class Overview(BaseModel):
    at: datetime
    chats: Chats
    periods: dict[Literal["today", "week"], PeriodNumbers] = Field(
        description="`week` is the last 7 days, today included, in the knowledge's time zone."
    )


class EventOut(BaseModel):
    id: int
    event_id: str
    type: str
    lead_id: int | None
    status: Literal["pending", "dead"]
    created_at: datetime
    attempts: int
    first_attempt_at: datetime | None
    last_attempt_at: datetime | None
    next_attempt_at: datetime | None
    last_error: str | None = Field(description="An HTTP status or an error type, never a body.")
    payload: dict[str, Any] = Field(description="Exactly what is posted.")


class EventList(BaseModel):
    events: list[EventOut] = Field(description="In delivery order, oldest first.")
    next_cursor: str | None = Field(description="Pass as `cursor` for more; null at the end.")


@metrics.get(
    "/conversions",
    response_model=Conversions,
    responses={**_AUTH, 422: {"model": ErrorBody, "description": "`from` after `to`."}},
    summary="Conversations → converted, per offering",
    description="The Overview's table. `from`/`to` (dates in the knowledge's time zone, both "
    "included) keep only leads first seen then, with their conversions whenever they happened.",
)
def get_conversions(
    request: Request,
    since: Annotated[date | None, Query(alias="from")] = None,
    until: Annotated[date | None, Query(alias="to")] = None,
) -> Conversions:
    if since and until and since > until:
        raise ApiError(422, "invalid_range", "`from` must not be after `to`.")
    deps = request.app.state.deps
    k = holder_of(request).current
    zone = k.settings.zone
    start = datetime.combine(since, time(), zone) if since else None
    end = datetime.combine(until + timedelta(days=1), time(), zone) if until else None
    with deps.session_factory() as session:
        rows, total = conversions.funnels(
            session, k, since=start, until=end, workspace_id=workspace_of(request)
        )
    return Conversions(
        since=since,
        until=until,
        offerings=[_funnel(f) for f in rows],
        all_leads=_funnel(total),
    )


@metrics.get("/overview", response_model=Overview, responses=_AUTH, summary="The Overview")
def get_overview(request: Request) -> Overview:
    deps = request.app.state.deps
    k = holder_of(request).current
    now = deps.clock()
    rules = priority.rules(k, now)
    today = start_of_day(now, k.settings.zone)
    with deps.session_factory() as session:
        counts = {
            key: count_chats(
                session, filters=filters, rules=rules, workspace_id=workspace_of(request)
            )
            for key, _label, filters, _params in tile_filters(today)
        }
        numbers = overview_numbers(
            session, now=now, zone=k.settings.zone, workspace_id=workspace_of(request)
        )
    return Overview(
        at=now,
        chats=Chats(**counts),
        periods={
            p: PeriodNumbers(
                new_leads=n.new_leads,
                messages_in=n.messages_in,
                messages_out=n.messages_out,
                median_first_reply_seconds=None
                if n.median_first_reply is None
                else n.median_first_reply.total_seconds(),
                sent_as_drafted=n.replies["as_drafted"],
                edited_then_sent=n.replies["edited"],
                written_by_owner=n.replies["by_owner"],
                sent_automatically=n.replies["automatic"],
                windows_missed=n.windows_missed,
            )
            for p in PERIODS
            for n in [numbers[p]]
        },
    )


@deliveries.get(
    "",
    response_model=EventList,
    responses={**_AUTH, 422: {"model": ErrorBody, "description": "`invalid_cursor`."}},
    summary="Outgoing events waiting or dead",
    description="Delivered events aren't listed. A dead event stopped being retried after 24 "
    "hours of failures; `POST /api/events/{id}/retry` sends it again.",
)
def list_events(
    request: Request,
    status: Literal["pending", "dead"] = "dead",
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> EventList:
    after = 0
    if cursor is not None:
        if not cursor.isdigit():
            raise ApiError(422, "invalid_cursor", "Pass back the `next_cursor` you were given.")
        after = int(cursor)
    query = (
        for_workspace(select(Event), Event, workspace_of(request))
        .where(Event.status == status, Event.id > after)
        .order_by(Event.id)
        .limit(limit + 1)
    )
    with request.app.state.deps.session_factory() as session:
        rows = list(session.scalars(query))
        more = len(rows) > limit
        rows = rows[:limit]
        return EventList(
            events=[_event(e) for e in rows],
            next_cursor=str(rows[-1].id) if more else None,
        )


@deliveries.post(
    "/{event_id}/retry",
    response_model=EventOut,
    responses={
        **_AUTH,
        404: {"model": ErrorBody, "description": "`event_not_found`."},
        409: {"model": ErrorBody, "description": "`not_dead`: only a dead event is retried."},
    },
    summary="Send a dead event again",
    description="It is due at once, with a fresh 24 hours of retries, and goes before the "
    "lead's later waiting events, which wait for it again. `event_id` is the number `id`.",
)
def retry_event(request: Request, event_id: int) -> EventOut:
    with request.app.state.deps.session_factory() as session:
        event = get_in_workspace(session, Event, event_id, workspace_of(request))
        if event is None:
            raise ApiError(404, "event_not_found", "No event with this id.")
        try:
            event_sender.retry(session, event)
        except ValueError:
            raise ApiError(409, "not_dead", f"This event is {event.status}, not dead.") from None
        return _event(event)


def _funnel(f: conversions.Funnel) -> FunnelOut:
    return FunnelOut(
        offering_id=f.offering_id,
        label=f.label,
        conversations=f.conversations,
        converted=f.converted,
        small_sample=f.small,
    )


def _event(e: Event) -> EventOut:
    return EventOut(
        id=e.id,
        event_id=e.event_id,
        type=e.type,
        lead_id=e.lead_id,
        status=e.status,
        created_at=e.created_at,
        attempts=e.attempts,
        first_attempt_at=e.first_attempt_at,
        last_attempt_at=e.last_attempt_at,
        next_attempt_at=e.next_attempt_at,
        last_error=e.last_error,
        payload=e.payload,
    )
