"""Offerings sent by the business's own system (BW-130): `PUT /api/offerings` with the whole list
whenever it changes, instead of Wingman fetching `offerings_url` with a token.

A list is checked exactly as a fetch from `offerings_url` is, together with the live knowledge
files; one that passes is kept in the database, replaces the knowledge folder's offerings
(offerings.yaml or offerings_url) and is live at once, sent as one `knowledge.changed` event with
`how: "sent"`. Sending the same list again changes nothing. `DELETE` goes back to the folder's.

They are the calling key's workspace's own (BW-122).

Auth and error shape are the messaging API's (`web/api.py`).
"""

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from wingman_leads.knowledge.holder import ReloadResult
from wingman_leads.knowledge.models import Offering
from wingman_leads.web.api import PREFIX, ApiError, ErrorBody, holder_of, needs

router = APIRouter(prefix=f"{PREFIX}/offerings", dependencies=[needs("knowledge")])

_AUTH = {401: {"model": ErrorBody, "description": "Missing or wrong API key."}}
# Far above any real list; keeps a request's body bounded.
MAX_OFFERINGS = 1000


class OfferingsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offerings: list[dict[str, Any]] = Field(
        max_length=MAX_OFFERINGS,
        description="The whole list, replacing the last one, in the shape `offerings_url` "
        "answers with: each `{id, name, status, starts_at, location, price, payment_link, "
        "details}` as in offerings.yaml.",
    )


class OfferingsOut(BaseModel):
    version: str = Field(description="The live knowledge version id, as drafts record it.")
    source: Literal["api", "url", "file"] = Field(
        description="Where the live offerings come from: `api` (sent here), `url` (fetched from "
        "`offerings_url` in settings.yaml) or `file` (offerings.yaml)."
    )
    sent_at: datetime | None = Field(
        description="When your system last sent them (the same list again included); null "
        "unless `source` is `api`."
    )
    problems: list[str] = Field(
        description="Why offerings kept here couldn't go live at start (they no longer pass with "
        "the knowledge files), so the folder's are used until a list is sent again; usually "
        "empty."
    )
    offerings: list[Offering] = Field(description="The live offerings.")


_REFUSED = {
    422: {
        "model": ErrorBody,
        "description": "`invalid_request`: the list isn't one, or wouldn't pass the checks with "
        "the knowledge files (each problem in `problems`). Nothing changed.",
    }
}


@router.get("", response_model=OfferingsOut, responses=_AUTH, summary="The live offerings")
def offerings(request: Request) -> OfferingsOut:
    return _out(holder_of(request))


@router.put(
    "",
    response_model=OfferingsOut,
    responses={**_AUTH, **_REFUSED},
    summary="Send your offerings",
    description="The whole list, whenever it changes. Checked as a fetch from `offerings_url` "
    "is, with the knowledge files; if it passes it is kept, replaces the knowledge folder's "
    'offerings and is live at once (`knowledge.changed`, `how: "sent"`); the next draft uses '
    "it. The same list again (in any key order) changes nothing but `sent_at`. A restart keeps "
    "it.",
)
def send_offerings(request: Request, body: OfferingsBody) -> OfferingsOut:
    holder = holder_of(request)
    result = holder.put_offerings(body.offerings)
    if not result.ok:
        raise _invalid(result)
    return _out(holder)


@router.delete(
    "",
    response_model=OfferingsOut,
    responses={
        **_AUTH,
        409: {
            "model": ErrorBody,
            "description": "`folder_offerings_fail`: the knowledge folder's own offerings "
            "(offerings.yaml, or fetched from `offerings_url`) don't pass, so the sent ones stay "
            "(each problem in `problems`).",
        },
    },
    summary="Go back to the folder's offerings",
    description="Forget the offerings sent here: offerings.yaml, or `offerings_url`, applies "
    "again, if it passes the checks. With none sent, changes nothing.",
)
def forget_offerings(request: Request) -> OfferingsOut:
    holder = holder_of(request)
    result = holder.clear_offerings()
    if not result.ok:
        if result.code == "folder":
            raise ApiError(
                409,
                "folder_offerings_fail",
                "The knowledge folder's own offerings don't pass the checks, so the offerings "
                "your system sent stay live.",
                extra={"problems": _problems(result.errors)},
            )
        raise _invalid(result)
    return _out(holder)


def _out(holder) -> OfferingsOut:
    k = holder.current
    sent = holder.offerings_sent
    return OfferingsOut(
        version=k.version,
        source=holder.offerings_source,
        sent_at=sent.sent_at if sent is not None else None,
        problems=list(holder.sent_problems),
        offerings=k.offerings,
    )


def _invalid(result: ReloadResult) -> ApiError:
    if result.code == "retired":
        return ApiError(409, "settings_changed", result.errors[0])
    return ApiError(
        422,
        "invalid_request",
        "The offerings wouldn't pass the checks, so nothing changed.",
        extra={"problems": _problems(result.errors)},
    )


def _problems(errors: list[str]) -> list[dict[str, str]]:
    return [{"field": "offerings", "problem": e} for e in errors]
