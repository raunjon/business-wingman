"""Settings on the messaging API (BW-90): read and change how Wingman behaves, as the Settings
page does.

`GET /api/settings` gives what the page shows: each category's and stage's mode and readiness,
the drafting model and effort, the reply wait, the WhatsApp connection, and whose Claude key is
used with what is left of its month's budget (BW-125). Each change goes
through `core.settings_changes`, as the page's buttons do, and is kept with the key's name and
sent as `settings.changed`. Switching to automatic before a category or stage is ready answers
409 with its readiness unless the caller passes `force: true`; the change is then marked forced.
Settings in `.env` (credentials, URLs) aren't here. Auth and error shape are the messaging API's
(`web/api.py`).
"""

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from wingman_leads.assistant.models import EFFORTS, SUPPORTED_MODELS
from wingman_leads.channels.whatsapp_cloud import CheckError
from wingman_leads.core import claude_accounts, settings_changes
from wingman_leads.core.drafting import current_choice
from wingman_leads.core.reply_wait import MAX_SECONDS, current_wait
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID
from wingman_leads.web import webhooks
from wingman_leads.web.api import (
    PREFIX,
    ApiError,
    ErrorBody,
    holder_of,
    needs,
    resolved_of,
    workspace_of,
)
from wingman_leads.web.settings_page import (
    category_stats_for,
    stage_stats_for,
    whatsapp_status,
)

router = APIRouter(prefix=f"{PREFIX}/settings")

_AUTH = {401: {"model": ErrorBody, "description": "Missing or wrong API key."}}
Mode = Literal["approval", "auto"]


class Readiness(BaseModel):
    decided: int = Field(description="Decisions a person made.")
    sent_unedited: int
    sent_edited: int
    unedited_rate: float | None = Field(description="sent_unedited / decided; null until one.")
    ready: bool = Field(description="Enough decisions, sent unedited often enough.")


class CategoryOut(BaseModel):
    id: str
    description: str
    sensitive: bool = Field(description="Its replies always go to a person.")
    mode: Mode
    readiness: Readiness
    replied_myself: int
    handled_outside: int


class StageOut(BaseModel):
    id: str
    name: str
    template: str
    mode: Mode
    readiness: Readiness
    dismissed: int
    asks_for_money: bool


class ModelOut(BaseModel):
    id: str
    name: str


class DraftingOut(BaseModel):
    model: str
    effort: str
    models: list[ModelOut]
    efforts: list[str]


class ReplyWaitOut(BaseModel):
    seconds: int
    from_settings_page: bool = Field(description="False: the value in settings.yaml applies.")
    settings_yaml_seconds: int
    max_seconds: int


class WhatsAppOut(BaseModel):
    connected: bool
    phone_number_id: str | None = None
    business_account_id: str | None = None
    webhook_url: str | None = None
    last_inbound_at: datetime | None = None
    last_report_at: datetime | None = None


class ClaudeOut(BaseModel):
    """Whose Anthropic key Claude is called with, and what is left on the host's."""

    key: Literal["own", "host"] = Field(
        description="`own`: the workspace's; `host`: the one whoever hosts Wingman pays for."
    )
    key_refused_at: datetime | None = Field(
        description="When Anthropic refused the workspace's own key; null when it didn't. Drafts "
        "wait for a person until it is replaced: the host's key isn't used instead."
    )
    monthly_cap_usd: float | None = Field(
        description="The most the workspace may spend on the host's key in a month; null: no cap. "
        "It doesn't apply to its own key."
    )
    month_spend_usd: float = Field(
        description="Spent on the host's key this month (UTC), at list price."
    )
    budget_reached: bool = Field(
        description="The cap is spent: drafts wait for a person until next month."
    )


class Thresholds(BaseModel):
    min_decided: int
    min_unedited_rate: float


class SettingsOut(BaseModel):
    knowledge_version: str
    categories: list[CategoryOut]
    stages: list[StageOut]
    drafting: DraftingOut
    reply_wait: ReplyWaitOut
    whatsapp: WhatsAppOut
    claude: ClaudeOut
    ready_when: Thresholds = Field(description="What makes a category or stage ready.")


class ModeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Mode
    force: bool = Field(
        False, description="Switch to automatic even before it is ready; kept as forced."
    )


class DraftingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(description=", ".join(m.id for m in SUPPORTED_MODELS))
    effort: str = Field(description=", ".join(EFFORTS))


class ReplyWaitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seconds: int | None = Field(
        ge=0,
        le=MAX_SECONDS,
        description="Seconds to wait for the lead to stop typing; null: settings.yaml applies.",
    )


class ChangeOut(BaseModel):
    id: int
    at: datetime
    setting: Literal[
        "category_mode",
        "stage_mode",
        "drafting",
        "reply_wait",
        "workspace",
        "workspace_status",
        "api_key",
    ] = Field(
        description="`workspace_status` and `api_key`: the host made, suspended or resumed the "
        "workspace, or made or revoked a key of it (`target`, its name)."
    )
    target: str | None
    before: dict[str, Any] = Field(
        description="For `workspace`, the settings that changed, by name; a secret as a hint."
    )
    after: dict[str, Any]
    by: str = Field(description="The key's name, `dashboard`, or `admin` or `cli` (the host).")
    forced: bool


class History(BaseModel):
    changes: list[ChangeOut] = Field(description="Newest first, the latest 100.")


_NOT_FOUND = {404: {"model": ErrorBody, "description": "`category_not_found` / `stage_not_found`."}}
_NOT_READY = {
    409: {
        "model": ErrorBody,
        "description": "`not_ready`: not ready for automatic (with `readiness`); pass "
        "`force: true` to switch anyway.",
    }
}


@router.get(
    "",
    dependencies=[needs("knowledge")],
    response_model=SettingsOut,
    responses=_AUTH,
    summary="How Wingman behaves",
)
def get_settings(request: Request) -> SettingsOut:
    deps = request.app.state.deps
    k = holder_of(request).current
    ours, workspace_id = resolved_of(request), workspace_of(request)
    descriptions = {c.id: c.description for c in k.categories}
    with deps.session_factory() as session:
        choice = current_choice(session, ours, workspace_id)
        wait = current_wait(session, k.settings.debounce_seconds, workspace_id)
        whatsapp = whatsapp_status(session, deps, workspace_id)
        claude = claude_accounts.status(
            session, deps.workspace_settings, workspace_id, deps.clock()
        )
        return SettingsOut(
            knowledge_version=k.version,
            categories=[
                CategoryOut(
                    id=c.category_id,
                    description=descriptions.get(c.category_id, ""),
                    sensitive=c.sensitive,
                    mode=c.mode,
                    readiness=_readiness(c),
                    replied_myself=c.replied_myself,
                    handled_outside=c.handled_outside,
                )
                for c in category_stats_for(session, deps, workspace_id, k)
            ],
            stages=[
                StageOut(
                    id=s.stage_id,
                    name=s.name,
                    template=s.template,
                    mode=s.mode,
                    readiness=_readiness(s),
                    dismissed=s.dismissed,
                    asks_for_money=s.asks_for_money,
                )
                for s in stage_stats_for(session, deps, workspace_id, k)
            ],
            drafting=DraftingOut(
                model=choice.model,
                effort=choice.effort,
                models=[ModelOut(id=m.id, name=m.name) for m in SUPPORTED_MODELS],
                efforts=list(EFFORTS),
            ),
            reply_wait=ReplyWaitOut(
                seconds=wait.seconds,
                from_settings_page=wait.from_settings_page,
                settings_yaml_seconds=k.settings.debounce_seconds,
                max_seconds=MAX_SECONDS,
            ),
            whatsapp=WhatsAppOut(connected=False)
            if whatsapp is None
            else WhatsAppOut(
                connected=True,
                phone_number_id=whatsapp.phone_number_id,
                business_account_id=whatsapp.business_account_id,
                webhook_url=whatsapp.webhook_url,
                last_inbound_at=whatsapp.last_inbound_at,
                last_report_at=whatsapp.last_report_at,
            ),
            claude=ClaudeOut(
                key=claude.paid_by,
                key_refused_at=claude.key_refused_at,
                monthly_cap_usd=claude.monthly_cap_usd,
                month_spend_usd=round(claude.host_spend_usd, 6),
                budget_reached=claude.budget_reached,
            ),
            ready_when=Thresholds(
                min_decided=ours.auto_ready_min_decided,
                min_unedited_rate=ours.auto_ready_min_unedited_rate,
            ),
        )


@router.put(
    "/categories/{category_id}/mode",
    dependencies=[needs("knowledge")],
    response_model=CategoryOut,
    responses={
        **_AUTH,
        **_NOT_FOUND,
        **_NOT_READY,
        422: {"model": ErrorBody, "description": "`sensitive`: its replies always go to a person."},
    },
    summary="A category's mode",
)
def set_category_mode(request: Request, category_id: str, body: ModeBody) -> CategoryOut:
    deps = request.app.state.deps
    k = holder_of(request).current
    category = next((c for c in k.categories if c.id == category_id), None)
    if category is None:
        raise ApiError(404, "category_not_found", "No category with this id in the knowledge.")
    if body.mode == "auto" and category.sensitive:
        raise ApiError(422, "sensitive", "A sensitive category's replies always go to a person.")
    with deps.session_factory() as session:
        stats = _find(
            category_stats_for(session, deps, workspace_of(request), k), "category_id", category_id
        )
        _check_ready(body, stats)
        settings_changes.category_mode(
            session,
            category_id,
            body.mode,
            k=k,
            now=deps.clock(),
            who=_who(request),
            ready=stats.ready_for_auto,
            **_whose(request),
        )
    return next(c for c in get_settings(request).categories if c.id == category_id)


@router.put(
    "/stages/{stage_id}/mode",
    dependencies=[needs("knowledge")],
    response_model=StageOut,
    responses={**_AUTH, **_NOT_FOUND, **_NOT_READY},
    summary="A stage template's mode",
    description="Only an assistant stage that sends a template has one.",
)
def set_stage_mode(request: Request, stage_id: str, body: ModeBody) -> StageOut:
    deps = request.app.state.deps
    k = holder_of(request).current
    with deps.session_factory() as session:
        stats = _find(
            stage_stats_for(session, deps, workspace_of(request), k), "stage_id", stage_id
        )
        if stats is None:
            raise ApiError(
                404, "stage_not_found", "No assistant stage with this id sends a template."
            )
        _check_ready(body, stats)
        settings_changes.stage_mode(
            session,
            stage_id,
            body.mode,
            k=k,
            now=deps.clock(),
            who=_who(request),
            ready=stats.ready_for_auto,
            **_whose(request),
        )
    return next(s for s in get_settings(request).stages if s.id == stage_id)


@router.put(
    "/drafting",
    dependencies=[needs("knowledge")],
    response_model=DraftingOut,
    responses={**_AUTH, 422: {"model": ErrorBody, "description": "`invalid_choice`."}},
    summary="The drafting model and effort",
)
def set_drafting(request: Request, body: DraftingBody) -> DraftingOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        try:
            settings_changes.drafting(
                session,
                resolved_of(request),
                body.model,
                body.effort,
                now=deps.clock(),
                who=_who(request),
                **_whose(request),
            )
        except ValueError as exc:
            raise ApiError(422, "invalid_choice", str(exc)) from None
    return get_settings(request).drafting


@router.put(
    "/reply-wait",
    dependencies=[needs("knowledge")],
    response_model=ReplyWaitOut,
    responses=_AUTH,
    summary="How long to wait for the lead to stop typing",
)
def set_reply_wait(request: Request, body: ReplyWaitBody) -> ReplyWaitOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        settings_changes.reply_wait(
            session,
            None if body.seconds is None else str(body.seconds),
            knowledge_seconds=holder_of(request).current.settings.debounce_seconds,
            now=deps.clock(),
            who=_who(request),
            **_whose(request),
        )
    return get_settings(request).reply_wait


class NumberOut(BaseModel):
    display_phone_number: str | None
    verified_name: str | None
    quality_rating: str | None


@router.post(
    "/whatsapp/check",
    response_model=NumberOut,
    responses={
        **_AUTH,
        409: {"model": ErrorBody, "description": "`not_connected`: WhatsApp isn't set up."},
        502: {
            "model": ErrorBody,
            "description": "`check_failed` (with `reason`): Meta didn't confirm the number.",
        },
    },
    summary="Check the WhatsApp connection with Meta",
    description="Asks Meta about the configured number, as the Settings page's Check "
    "connection does: proves the token, the number id and the Graph version work together. "
    "Sends nothing.",
)
def check_whatsapp(request: Request) -> NumberOut:
    core = request.app.state.deps.core_for(workspace_of(request))
    channel = core.channels.get(webhooks.CHANNEL)
    if channel is None:
        raise ApiError(409, "not_connected", "WhatsApp isn't connected; there is nothing to check.")
    try:
        number = channel.check_number()
    except CheckError as failed:
        raise ApiError(502, "check_failed", str(failed), extra={"reason": failed.reason}) from None
    return NumberOut(
        display_phone_number=number.display_phone_number,
        verified_name=number.verified_name,
        quality_rating=number.quality_rating,
    )


@router.get(
    "/history", response_model=History, responses=_AUTH, summary="The latest settings changes"
)
def history(request: Request) -> History:
    with request.app.state.deps.session_factory() as session:
        return History(
            changes=[
                ChangeOut(
                    id=c.id,
                    at=c.at,
                    setting=c.setting,
                    target=c.target,
                    before=c.before,
                    after=c.after,
                    by=c.by,
                    forced=c.forced,
                )
                for c in settings_changes.history(session, workspace_of(request))
            ]
        )


def _who(request: Request) -> settings_changes.Who:
    caller = request.state.api_key
    return settings_changes.Who(by=caller.name, api_key_id=caller.id)


def _whose(request: Request) -> dict[str, Any]:
    """The workspace a change is made in, and whether its `settings.changed` has somewhere to go,
    set over the API or in its settings (for the default the session says, core/events.py)."""
    workspace_id = workspace_of(request)
    default = workspace_id == DEFAULT_WORKSPACE_ID
    integration = request.app.state.deps.integration
    return dict(
        workspace_id=workspace_id,
        events_on=None if default else integration.events(workspace_id) is not None,
    )


def _find(stats, field: str, wanted: str):
    return next((s for s in stats if getattr(s, field) == wanted), None)


def _readiness(stats) -> Readiness:
    return Readiness(
        decided=stats.decided,
        sent_unedited=stats.sent_unedited,
        sent_edited=stats.sent_edited,
        unedited_rate=stats.unedited_rate,
        ready=stats.ready_for_auto,
    )


def _check_ready(body: ModeBody, stats) -> None:
    """Readiness gates the switch from approval only: asking for automatic again (a retry) is
    no change, and readiness is never true once a mode is automatic."""
    switching = body.mode == "auto" and stats.mode != "auto"
    if switching and not body.force and not stats.ready_for_auto:
        raise ApiError(
            409,
            "not_ready",
            "Not ready for automatic sending yet; pass force: true to switch anyway.",
            extra={"readiness": _readiness(stats).model_dump()},
        )
