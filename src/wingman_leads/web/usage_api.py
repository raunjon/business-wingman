"""API usage (BW-84): `GET /api/usage`, the calls each API key made per day and how many of
them failed, as the Settings page shows them. Auth and error shape are the messaging API's
(`web/api.py`)."""

import datetime as dt
from collections.abc import Iterable
from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from wingman_leads.core import api_keys
from wingman_leads.core.claude_accounts import Paid
from wingman_leads.web.api import PREFIX, ApiError, ErrorBody, workspace_of

# The longest span one call may ask for.
MAX_DAYS = 366

router = APIRouter(prefix=PREFIX)


class UsageKey(BaseModel):
    id: int | None = Field(description="The key's id; null for Wingman itself.")
    name: str = Field(description="The key's name, or `Wingman itself`.")


class PaidOut(BaseModel):
    claude_calls: int
    cost_usd: float = Field(description="At list price, in US dollars.")
    unpriced_claude_calls: int = Field(
        description="Calls on a model Wingman doesn't list a price for (not in cost_usd)."
    )

    @classmethod
    def of(cls, paid: Paid) -> "PaidOut":
        return cls(
            claude_calls=paid.claude_calls,
            cost_usd=round(paid.cost_usd, 6),
            unpriced_claude_calls=paid.unpriced,
        )


class PaidBy(BaseModel):
    """The same Claude calls by whose Anthropic key they were made with (BW-125)."""

    own: PaidOut = Field(description="The workspace's own key.")
    host: PaidOut = Field(description="The key of whoever hosts Wingman.")


class UsageRow(BaseModel):
    date: dt.date = Field(description="The UTC day.")
    key: UsageKey = Field(
        description="The key, or Wingman itself for Claude spend no key caused (the dashboard, "
        "Cloud API leads, the CLI)."
    )
    calls: int = Field(description="API calls made with the key that day.")
    errors: int = Field(description="Of those, how many answered 400 or above.")
    claude_calls: int = Field(description="Claude calls the key caused that day.")
    cost_usd: float = Field(description="Their cost at list price, in US dollars.")
    unpriced_claude_calls: int = Field(
        description="Claude calls on a model Wingman doesn't list a price for (not in cost_usd)."
    )
    input_tokens: int
    output_tokens: int
    paid_by: PaidBy


class Usage(BaseModel):
    from_: date = Field(alias="from", description="The first day counted (UTC).")
    to: date = Field(description="The last day counted (UTC), included.")
    usage: list[UsageRow] = Field(description="Days with calls, newest first, then by key.")
    calls: int = Field(description="All API calls in the span.")
    errors: int = Field(description="All API errors in the span.")
    claude_calls: int = Field(description="All Claude calls in the span.")
    cost_usd: float = Field(description="All Claude spend in the span, in US dollars.")
    paid_by: PaidBy = Field(description="All Claude calls in the span, by whose key paid.")

    model_config = {"populate_by_name": True}


@router.get(
    "/usage",
    response_model=Usage,
    response_model_by_alias=True,
    responses={
        401: {"model": ErrorBody, "description": "Missing, wrong or revoked API key."},
        422: {"model": ErrorBody, "description": "The span is not valid."},
    },
    summary="API calls and Claude spend per key per day",
    description="Every key of your workspace: its API calls per day, with how many failed, and the "
    "Claude spend it caused (calls, list-price cost, tokens), from `from` to `to` (UTC days, both "
    "included; the last 30 days by default). A draft counts against the key that passed in the "
    "message it answers; a call the API asked for, against the calling key; the rest is `Wingman "
    "itself`. `paid_by` splits it by whose Anthropic key paid: the workspace's own, or the host's. "
    "`key` narrows it to one key. API calls are kept for 90 days.",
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
        rows = api_keys.usage(session, workspace_of(request), start, end, key)
    return Usage(
        from_=start,
        to=end,
        usage=[
            UsageRow(
                date=r.day,
                key=UsageKey(id=r.key_id, name=r.key_name),
                calls=r.calls,
                errors=r.errors,
                claude_calls=r.claude_calls,
                cost_usd=round(r.cost_usd, 6),
                unpriced_claude_calls=r.unpriced,
                input_tokens=r.input_tokens,
                output_tokens=r.output_tokens,
                paid_by=PaidBy(own=PaidOut.of(r.own), host=PaidOut.of(r.host)),
            )
            for r in rows
        ],
        calls=sum(r.calls for r in rows),
        errors=sum(r.errors for r in rows),
        claude_calls=sum(r.claude_calls for r in rows),
        cost_usd=round(sum(r.cost_usd for r in rows), 6),
        paid_by=PaidBy(own=_total(r.own for r in rows), host=_total(r.host for r in rows)),
    )


def _total(parts: Iterable[Paid]) -> PaidOut:
    total = Paid()
    for paid in parts:
        total.claude_calls += paid.claude_calls
        total.cost_usd += paid.cost_usd
        total.unpriced += paid.unpriced
    return PaidOut.of(total)
