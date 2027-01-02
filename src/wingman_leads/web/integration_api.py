"""Your system's relay and events settings on the API (BW-129), so nothing has to be copied into
Wingman's `.env`.

`PUT /api/integration` sets where replies to relay leads are handed (`relay.send_url`) and where
events are posted (`events.url`), each with the secret that signs it. Both parts are given every
time and each replaces the last; null clears a part, and the workspace's `RELAY_*` or `EVENTS_*`
settings (stored, or `.env`'s) apply again. What is set here wins over them and is used from the
next reply or event, with no restart. The checks are `.env`'s: an http:// or https:// address and
a secret of at least 32 characters. A refused change is 422 and changes nothing.

`GET /api/integration` says what applies and where it came from (`api`, `settings`, `env`, or
null for nothing set). Secrets are never returned: only whether one is set. Both are about the
workspace of the key that calls, and no other (BW-123). Auth and error shape
are the messaging API's (`web/api.py`).
"""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool

from wingman_leads.core.integration import Integration, Target
from wingman_leads.settings import MIN_API_KEY_LENGTH, http_url, long_secret
from wingman_leads.web.api import PREFIX, ErrorBody, workspace_of

router = APIRouter(prefix=f"{PREFIX}/integration")

_AUTH = {401: {"model": ErrorBody, "description": "Missing or wrong API key."}}
_SOURCE = (
    "`api`: set here; `settings`: stored in the workspace's settings; `env`: from .env; null: none."
)
_SECRET = f"At least {MIN_API_KEY_LENGTH} characters; never returned. Signs each post."


def _url(value: object) -> object:
    checked = http_url(value, "the address")
    if checked is None:
        raise ValueError("an http:// or https:// address is needed")
    return checked


def _secret(value: object) -> object:
    checked = long_secret(value, "the secret")
    if checked is None:
        raise ValueError(f"a secret of at least {MIN_API_KEY_LENGTH} characters is needed")
    return checked


class RelayIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    send_url: str = Field(description="Where Wingman posts each reply to a relay lead.")
    secret: str = Field(description=_SECRET)

    _check_url = field_validator("send_url", mode="before")(lambda cls, v: _url(v))
    _check_secret = field_validator("secret", mode="before")(lambda cls, v: _secret(v))


class EventsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(description="Where Wingman posts each event.")
    secret: str = Field(description=_SECRET)

    _check_url = field_validator("url", mode="before")(lambda cls, v: _url(v))
    _check_secret = field_validator("secret", mode="before")(lambda cls, v: _secret(v))


class IntegrationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    relay: RelayIn | None = Field(description="Null: the workspace's settings apply, or no relay.")
    events: EventsIn | None = Field(
        description="Null: the workspace's settings apply, or no events."
    )


Source = Literal["api", "settings", "env"]


class RelayOut(BaseModel):
    send_url: str | None
    secret_set: bool
    source: Source | None = Field(description=_SOURCE)


class EventsOut(BaseModel):
    url: str | None
    secret_set: bool
    source: Source | None = Field(description=_SOURCE)


class IntegrationOut(BaseModel):
    relay: RelayOut
    events: EventsOut
    updated_at: datetime | None = Field(description="When this was last set here; null: never.")


@router.get(
    "", response_model=IntegrationOut, responses=_AUTH, summary="Where replies and events go"
)
def get_integration(request: Request) -> IntegrationOut:
    return _out(request)


@router.put(
    "",
    response_model=IntegrationOut,
    responses={
        **_AUTH,
        422: {"model": ErrorBody, "description": "`invalid_request`: an address or secret."},
    },
    summary="Set where replies and events go",
)
async def set_integration(request: Request, body: IntegrationIn) -> IntegrationOut:
    deps = request.app.state.deps
    integration: Integration = request.app.state.integration

    def save() -> None:
        with deps.session_factory() as session:
            integration.save(
                session,
                relay=(body.relay.send_url, body.relay.secret) if body.relay else None,
                events=(body.events.url, body.events.secret) if body.events else None,
                by=request.state.api_key.name,
                now=deps.clock(),
                workspace_id=workspace_of(request),
            )

    # A database write: off the event loop.
    await run_in_threadpool(save)
    return await run_in_threadpool(_out, request)


def _out(request: Request) -> IntegrationOut:
    integration: Integration = request.app.state.integration
    workspace_id = workspace_of(request)
    with request.app.state.deps.session_factory() as session:
        relay = integration.relay(workspace_id, session)
        events = integration.events(workspace_id, session)
        updated_at = integration.updated_at(workspace_id, session)
    return IntegrationOut(
        relay=RelayOut(
            send_url=_url_of(relay), secret_set=relay is not None, source=_source(relay)
        ),
        events=EventsOut(
            url=_url_of(events), secret_set=events is not None, source=_source(events)
        ),
        updated_at=updated_at,
    )


def _url_of(target: Target | None) -> str | None:
    return None if target is None else target.url


def _source(target: Target | None) -> Source | None:
    return None if target is None else target.source
