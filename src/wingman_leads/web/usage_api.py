"""API usage (BW-84): `GET /api/usage`, the calls each API key made per day and how many of
them failed, as the Settings page shows them. Auth and error shape are the messaging API's
(`web/api.py`)."""

import datetime as dt
from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from wingman_leads.core import api_keys
from wingman_leads.web.api import PREFIX, ApiError, ErrorBody

# The longest span one call may ask for.
MAX_DAYS = 366

router = APIRouter(prefix=PREFIX)


class UsageKey(BaseModel):
    id: int
    name: str


class UsageRow(BaseModel):
    date: dt.date = Field(description="The UTC day.")
    key: UsageKey
    calls: int = Field(description="Calls made with the key that day.")
    errors: int = Field(description="Of those, how many answered 400 or above.")


class Usage(BaseModel):
    from_: date = Field(alias="from", description="The first day counted (UTC).")
    to: date = Field(description="The last day counted (UTC), included.")
    usage: list[UsageRow] = Field(description="Days with calls, newest first, then by key.")
    calls: int = Field(description="All calls in the span.")
    errors: int = Field(description="All errors in the span.")

    model_config = {"populate_by_name": True}


@router.get(
    "/usage",
    response_model=Usage,
    response_model_by_alias=True,
    responses={
        401: {"model": ErrorBody, "description": "Missing, wrong or revoked API key."},
        422: {"model": ErrorBody, "description": "The span is not valid."},
    },
    summary="Calls per API key per day",
    description="Every key's calls per day, with how many failed, from `from` to `to` (UTC "
    "days, both included; the last 30 days by default). `key` narrows it to one key. Usage is "
    "kept for 90 days.",
)
def usage(
    request: Request,
    from_: Annotated[date | None, Query(alias="from", description="First day, YYYY-MM-DD.")] = None,
    to: Annotated[date | None, Query(description="Last day, YYYY-MM-DD.")] = None,
    key: Annotated[int | None, Query(description="Only this key (its id).")] = None,
) -> Usage:
    deps = request.app.state.deps
    end = to if to is not None else deps.clock().date()
    start = from_ if from_ is not None else end - timedelta(days=api_keys.USAGE_DAYS - 1)
    if start > end:
        raise ApiError(422, "invalid_request", "`from` must not be after `to`.")
    if (end - start).days >= MAX_DAYS:
        raise ApiError(422, "invalid_request", f"Ask for at most {MAX_DAYS} days at a time.")
    with deps.session_factory() as session:
        rows = api_keys.usage(session, start, end, key)
    return Usage(
        from_=start,
        to=end,
        usage=[
            UsageRow(
                date=r.day,
                key=UsageKey(id=r.key_id, name=r.key_name),
                calls=r.calls,
                errors=r.errors,
            )
            for r in rows
        ],
        calls=sum(r.calls for r in rows),
        errors=sum(r.errors for r in rows),
    )
