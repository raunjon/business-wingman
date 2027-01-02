"""The host's admin API (BW-121): make a workspace with its first key, set its settings, suspend and
resume it, and make and revoke its keys, as `wingman workspaces` does from the command line; and
what each workspace spent on Claude in a month, to bill by (BW-125).

Everything here is under `/api/admin/` and needs `Authorization: Bearer <WINGMAN_ADMIN_KEY>`, set in
the host's environment. Without one set there is no admin API: every route answers 404. A
workspace's API key gets 401 here, and the admin key 401 everywhere else, so neither opens what the
other does; the calls are logged, not counted in any workspace's usage.

A key's secret is in the answer that made it and never again. A setting's secret is only ever
returned as a hint. Error shape is the messaging API's (`web/api.py`).
"""

from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from wingman_leads.core import claude_accounts, workspaces
from wingman_leads.core.api_keys import NAME_MAX as KEY_NAME_MAX
from wingman_leads.core.settings_changes import Who
from wingman_leads.core.workspace_settings import InvalidSettings
from wingman_leads.db.models import ApiKey, Workspace
from wingman_leads.web.api import ADMIN_PREFIX, ApiError, ErrorBody, admin_only
from wingman_leads.web.usage_api import PaidOut
from wingman_leads.web.webhooks import callback_url

WHO = Who(by="admin")


async def _admin(request: Request) -> None:
    """The middleware checked the key (`api.install`); this only makes sure it did."""
    if not getattr(request.state, "admin", False):
        raise admin_only()


router = APIRouter(prefix=f"{ADMIN_PREFIX}/workspaces", dependencies=[Depends(_admin)])
spend = APIRouter(prefix=ADMIN_PREFIX, dependencies=[Depends(_admin)])

_AUTH: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorBody, "description": "Missing or wrong admin key."}
}
_FOUND = {
    **_AUTH,
    404: {
        "model": ErrorBody,
        "description": "`workspace_not_found`; or `not_found`: no WINGMAN_ADMIN_KEY is set.",
    },
}
_SETTINGS = {
    422: {
        "model": ErrorBody,
        "description": "`invalid_settings`: they don't pass `.env`'s rules as a whole (each "
        "problem in `problems`); or `invalid_request`. Nothing is written.",
    }
}
_INVALID = {422: {"model": ErrorBody, "description": "`invalid_request`: the name."}}

Changes = Annotated[
    dict[str, str | int | float | None],
    Field(
        description="The workspace's own settings by name, in lower case as `.env` names them "
        "(`relay_send_url`, `whatsapp_access_token`): the README's Configuration section lists "
        "them. Secrets need WINGMAN_SECRETS_KEY set.",
        json_schema_extra={"example": {"wingman_effort": "low"}},
    ),
]


class NewWorkspace(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(
        pattern=workspaces.SLUG,
        max_length=workspaces.SLUG_MAX,
        description="Its name in these routes: lower-case letters, digits and single hyphens. "
        "It can't be changed.",
        json_schema_extra={"example": "acme-events"},
    )
    name: str = Field(max_length=workspaces.NAME_MAX, description="The business, for people.")
    settings: Changes = Field(default_factory=dict)


class SettingsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    settings: Changes


class NewKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=KEY_NAME_MAX, description="The system that will use it.")


class KeyOut(BaseModel):
    id: int
    name: str
    hint: str = Field(description="Enough of the secret to tell keys apart.")
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


class KeyMade(KeyOut):
    secret: str = Field(description="The key itself. Shown only in this answer: keep it now.")


class WorkspaceSummary(BaseModel):
    slug: str
    name: str
    status: Literal["active", "suspended"]
    created_at: datetime
    last_activity_at: datetime | None = Field(
        description="When one of its keys last called the API, or a lead last wrote if later."
    )


class WorkspaceList(BaseModel):
    workspaces: list[WorkspaceSummary] = Field(description="The default one first, then by age.")


class WorkspaceOut(WorkspaceSummary):
    settings: dict[str, str] = Field(
        description="What is stored for it, by name; a secret only as a hint. The default "
        "workspace's settings that come from `.env` aren't listed.",
        json_schema_extra={"example": {"relay_secret": "…9f3c"}},
    )
    keys: list[KeyOut] = Field(description="Live ones first, then newest first.")
    whatsapp_webhook_url: str = Field(
        description="The callback URL to give Meta for its number. It answers once the "
        "workspace's `whatsapp_*` settings are set."
    )


class WorkspaceMade(WorkspaceOut):
    key: KeyMade = Field(description="Its first key, named `operator`.")


@router.post(
    "",
    status_code=201,
    response_model=WorkspaceMade,
    responses={
        **_AUTH,
        404: {"model": ErrorBody, "description": "`not_found`: no WINGMAN_ADMIN_KEY is set."},
        409: {"model": ErrorBody, "description": "`slug_taken`: another workspace has it."},
        **_SETTINGS,
    },
    summary="Make a workspace and its first key",
    description="It starts with the settings given here and nothing else: no leads, and nothing "
    "from `.env` or the default workspace. All of it is made or none.",
)
def create_workspace(request: Request, body: NewWorkspace) -> WorkspaceMade:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        try:
            workspace, key, secret = workspaces.create(
                session,
                deps.workspace_settings,
                body.slug,
                body.name,
                body.settings,
                who=WHO,
                now=deps.clock(),
            )
        except InvalidSettings as exc:
            raise _invalid_settings(exc) from None
        except workspaces.SlugTaken as exc:
            raise ApiError(409, "slug_taken", str(exc)) from None
        except ValueError as exc:
            raise ApiError(422, "invalid_request", str(exc)) from None
        made = _out(request, session, workspace)
        return WorkspaceMade(**made.model_dump(), key=_made(key, secret))


@router.get(
    "",
    response_model=WorkspaceList,
    responses={
        **_AUTH,
        404: {"model": ErrorBody, "description": "`not_found`: no WINGMAN_ADMIN_KEY is set."},
    },
    summary="Every workspace",
)
def list_workspaces(request: Request) -> WorkspaceList:
    with request.app.state.deps.session_factory() as session:
        return WorkspaceList(
            workspaces=[
                WorkspaceSummary(
                    **_fields(w), last_activity_at=workspaces.last_activity(session, w.id)
                )
                for w in workspaces.every(session)
            ]
        )


@router.get(
    "/{slug}",
    response_model=WorkspaceOut,
    responses=_FOUND,
    summary="One workspace, its settings and keys",
)
def get_workspace(request: Request, slug: str) -> WorkspaceOut:
    with request.app.state.deps.session_factory() as session:
        return _out(request, session, _find(session, slug))


@router.put(
    "/{slug}/settings",
    response_model=WorkspaceOut,
    responses={**_FOUND, **_SETTINGS},
    summary="Change its settings",
    description="Only the settings given change; null clears one. They are checked together with "
    "those it has, apply without a restart (except where the knowledge comes from), and are sent "
    "to its own events address as `settings.changed`.",
)
def change_settings(request: Request, slug: str, body: SettingsBody) -> WorkspaceOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        workspace = _find(session, slug)
        try:
            deps.workspace_settings.save(
                session, workspace.id, body.settings, who=WHO, now=deps.clock()
            )
        except InvalidSettings as exc:
            raise _invalid_settings(exc) from None
        return _out(request, session, workspace)


@router.post(
    "/{slug}/keys",
    status_code=201,
    response_model=KeyMade,
    responses={**_FOUND, **_INVALID},
    summary="Make another key",
)
def create_key(request: Request, slug: str, body: NewKey) -> KeyMade:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        workspace = _find(session, slug)
        try:
            key, secret = workspaces.create_key(
                session, workspace, body.name, who=WHO, now=deps.clock()
            )
        except ValueError as exc:
            raise ApiError(422, "invalid_request", str(exc)) from None
        return _made(key, secret)


@router.delete(
    "/{slug}/keys/{key_id}",
    response_model=KeyOut,
    responses={
        **_AUTH,
        404: {"model": ErrorBody, "description": "`workspace_not_found` or `key_not_found`."},
    },
    summary="Revoke a key",
    description="It is refused at once. Its usage is kept; revoking it again changes nothing.",
)
def revoke_key(request: Request, slug: str, key_id: int) -> KeyOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        workspace = _find(session, slug)
        key = workspaces.revoke_key(session, workspace, key_id, who=WHO, now=deps.clock())
        if key is None:
            raise ApiError(404, "key_not_found", "This workspace has no key with this id.")
        return _key(key)


@router.post(
    "/{slug}/suspend",
    response_model=WorkspaceOut,
    responses=_FOUND,
    summary="Suspend it",
    description="Its keys get `403 workspace_suspended` at once, its background work (drafts, "
    "automatic sends, events) stops, and its events wait. All its data is kept.",
)
def suspend(request: Request, slug: str) -> WorkspaceOut:
    return _set_status(request, slug, "suspended")


@router.post(
    "/{slug}/resume",
    response_model=WorkspaceOut,
    responses=_FOUND,
    summary="Resume it",
    description="Its keys work again, and what waited goes on.",
)
def resume(request: Request, slug: str) -> WorkspaceOut:
    return _set_status(request, slug, "active")


def _set_status(request: Request, slug: str, status: str) -> WorkspaceOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        workspace = _find(session, slug)
        workspaces.set_status(session, workspace, status, who=WHO, now=deps.clock())
        return _out(request, session, workspace)


def _find(session: Session, slug: str) -> Workspace:
    workspace = workspaces.get(session, slug)
    if workspace is None:
        raise ApiError(404, "workspace_not_found", "There is no workspace with this slug.")
    return workspace


def _invalid_settings(exc: InvalidSettings) -> ApiError:
    return ApiError(
        422,
        "invalid_settings",
        "The settings don't pass, so nothing was written.",
        extra={"problems": [{"field": "settings", "problem": e} for e in exc.errors]},
    )


def _fields(workspace: Workspace) -> dict[str, Any]:
    return {name: getattr(workspace, name) for name in ("slug", "name", "status", "created_at")}


def _out(request: Request, session: Session, workspace: Workspace) -> WorkspaceOut:
    seen = workspaces.overview(session, request.app.state.deps.workspace_settings, workspace)
    return WorkspaceOut(
        **_fields(workspace),
        last_activity_at=seen.last_activity_at,
        settings=seen.settings,
        keys=[_key(key) for key in seen.keys],
        whatsapp_webhook_url=callback_url(
            request.app.state.deps.settings.public_base_url, workspace
        ),
    )


def _key(key: ApiKey) -> KeyOut:
    return KeyOut(**{name: getattr(key, name) for name in KeyOut.model_fields})


def _made(key: ApiKey, secret: str) -> KeyMade:
    return KeyMade(**_key(key).model_dump(), secret=secret)


class WorkspaceSpend(BaseModel):
    slug: str
    name: str
    status: Literal["active", "suspended"]
    host: PaidOut = Field(description="Claude calls on the host's key: what the host paid.")
    own: PaidOut = Field(description="Claude calls on the workspace's own key.")
    monthly_cap_usd: float | None = Field(
        description="Its `host_key_monthly_cap_usd` now; null: no cap."
    )


class MonthSpend(BaseModel):
    month: str = Field(
        description="The UTC month, YYYY-MM.", json_schema_extra=dict(example="2026-12")
    )
    workspaces: list[WorkspaceSpend] = Field(
        description="Every workspace, those that spent nothing too; the default one first."
    )


@spend.get(
    "/usage",
    response_model=MonthSpend,
    responses={
        **_AUTH,
        404: {"model": ErrorBody, "description": "`not_found`: no WINGMAN_ADMIN_KEY is set."},
        422: {"model": ErrorBody, "description": "`invalid_request`: the month."},
    },
    summary="What every workspace spent on Claude in a month",
    description="By whose key paid, at Claude's list prices: the host's key is what the host can "
    "bill for. Calls on a model with no listed price are counted, not priced.",
)
def month_spend(
    request: Request,
    month: Annotated[
        str | None,
        Query(pattern=r"^20\d\d-(0[1-9]|1[0-2])$", description="YYYY-MM (UTC); default: this one."),
    ] = None,
) -> MonthSpend:
    deps = request.app.state.deps
    first = claude_accounts.month_of(
        deps.clock() if month is None else date.fromisoformat(f"{month}-01")
    )
    found = []
    with deps.session_factory() as session:
        for workspace in workspaces.every(session):
            spent = claude_accounts.month_spend(session, workspace.id, first)
            ours = deps.workspace_settings.resolve(session, workspace.id)
            found.append(
                WorkspaceSpend(
                    slug=workspace.slug,
                    name=workspace.name,
                    status=workspace.status,
                    host=PaidOut.of(spent["host"]),
                    own=PaidOut.of(spent["own"]),
                    monthly_cap_usd=ours.host_key_monthly_cap_usd,
                )
            )
    return MonthSpend(month=first.strftime("%Y-%m"), workspaces=found)
