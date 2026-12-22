"""The lead list on the messaging API (BW-77): `GET /api/leads`, the Leads page's list for the
business's own system, in the same order (warm, then cool, then cold; whoever wrote last
first) and with the same filters. For ThirtyPlus, the operator panel's call list.

`lead.interest_changed` events push changes; this is for showing the list and catching up.
Interest moves while you page, so a lead can move between pages; page through quickly or
narrow the list with filters. Auth and error shape are the messaging API's (`web/api.py`).
"""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from wingman_leads.core import lead_offerings
from wingman_leads.core.views import ChatFilter, ChatStatus, ChatSummary, all_chats, count_chats
from wingman_leads.db.models import InterestLevel
from wingman_leads.web.api import PREFIX, ApiError, ErrorBody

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
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> LeadList:
    deps = request.app.state.deps
    k = deps.holder.current
    about = None
    if offering is not None:
        about = lead_offerings.choice(k, offering)
        if about is None:
            raise ApiError(422, "invalid_request", f"No offering '{offering}' in the knowledge.")
    filters = ChatFilter(status=status, channel=channel, interest=interest, offering=about)
    with deps.session_factory() as session:
        total = count_chats(session, filters=filters)
        chats = all_chats(session, filters=filters, order="interest", limit=limit, offset=offset)
        links = lead_offerings.current_many(session, [c.lead.id for c in chats], k)
        leads = [_summary(c, links[c.lead.id]) for c in chats]
    more = offset + limit < total
    return LeadList(leads=leads, total=total, next_offset=offset + limit if more else None)


def _summary(chat: ChatSummary, link: lead_offerings.Link | None) -> LeadSummary:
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
        created_at=lead.created_at,
        last_inbound_at=lead.last_inbound_at,
        last_message_at=chat.last_message.created_at if chat.last_message else None,
    )
