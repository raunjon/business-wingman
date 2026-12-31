"""The settings page: the drafting model, the WhatsApp connection, per-category stats and modes,
live knowledge reload, and API keys with their usage (BW-84).

All of it is the workspace's the dashboard shows (BW-126); what is stored for it (its number,
secrets, knowledge source) is set on the Workspaces page. Needs a logged-in session, like every
dashboard page.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wingman_leads.assistant.models import EFFORTS, SUPPORTED_MODELS
from wingman_leads.channels.whatsapp_cloud import CheckError, NumberCheck
from wingman_leads.core import api_keys, claude_accounts, settings_changes, template_sends
from wingman_leads.core.automation import category_stats
from wingman_leads.core.drafting import current_choice
from wingman_leads.core.integration import Integration
from wingman_leads.core.reply_wait import MAX_SECONDS, current_wait
from wingman_leads.db.models import DeliveryReport, Event, Message, Workspace
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.holder import ReloadResult
from wingman_leads.knowledge.models import Knowledge
from wingman_leads.web import webhooks
from wingman_leads.web.page_workspace import (
    DASHBOARD,
    chosen,
    holder_of,
    resolved_of,
    workspace_of,
)

router = APIRouter(dependencies=DASHBOARD)


def _whose(request: Request) -> dict[str, Any]:
    """The workspace a change is made in, and whether its `settings.changed` has somewhere to go
    (for the default the session says), as `settings_api` has it."""
    workspace_id = workspace_of(request)
    default = workspace_id == DEFAULT_WORKSPACE_ID
    return {
        "workspace_id": workspace_id,
        "events_on": None if default else resolved_of(request).events_configured,
    }


@router.get("/settings")
def settings_page(request: Request) -> Response:
    return _render(request)


@router.post("/settings/categories/{category_id}/mode")
def change_mode(request: Request, category_id: str, mode: Annotated[str, Form()] = "") -> Response:
    deps = request.app.state.deps
    k, whose = holder_of(request).current, _whose(request)
    with deps.session_factory() as session:
        try:
            settings_changes.category_mode(
                session,
                category_id,
                mode,
                k=k,
                now=deps.clock(),
                who=settings_changes.Who(),
                ready=category_ready(session, deps, category_id, workspace_of(request), k),
                **whose,
            )
        except ValueError as exc:
            return _render(request, error=str(exc), status_code=400)
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/stages/{stage_id}/mode")
def change_stage_mode(
    request: Request, stage_id: str, mode: Annotated[str, Form()] = ""
) -> Response:
    """A stage's template: proposed for approval, or sent automatically (BW-81)."""
    deps = request.app.state.deps
    k, whose = holder_of(request).current, _whose(request)
    with deps.session_factory() as session:
        try:
            settings_changes.stage_mode(
                session,
                stage_id,
                mode,
                k=k,
                now=deps.clock(),
                who=settings_changes.Who(),
                ready=stage_ready(session, deps, stage_id, workspace_of(request), k),
                **whose,
            )
        except ValueError as exc:
            return _render(request, error=str(exc), status_code=400)
    return RedirectResponse("/settings#stage-actions", status_code=303)


@router.post("/settings/drafting")
def change_drafting(
    request: Request,
    model: Annotated[str, Form()] = "",
    effort: Annotated[str, Form()] = "",
) -> Response:
    deps = request.app.state.deps
    ours, whose = resolved_of(request), _whose(request)
    with deps.session_factory() as session:
        try:
            settings_changes.drafting(
                session,
                ours,
                model,
                effort,
                now=deps.clock(),
                who=settings_changes.Who(),
                **whose,
            )
        except ValueError as exc:
            return _render(request, error=str(exc), status_code=400)
    return RedirectResponse("/settings?saved=drafting", status_code=303)


@router.post("/settings/reply-wait")
def change_reply_wait(request: Request, seconds: Annotated[str, Form()] = "") -> Response:
    deps = request.app.state.deps
    k, whose = holder_of(request).current, _whose(request)
    with deps.session_factory() as session:
        try:
            settings_changes.reply_wait(
                session,
                seconds,
                knowledge_seconds=k.settings.debounce_seconds,
                now=deps.clock(),
                who=settings_changes.Who(),
                **whose,
            )
        except ValueError as exc:
            return _render(request, error=str(exc), status_code=400)
    return RedirectResponse("/settings?saved=wait", status_code=303)


@router.post("/settings/reply-wait/clear")
def clear_reply_wait(request: Request) -> Response:
    deps = request.app.state.deps
    k, whose = holder_of(request).current, _whose(request)
    with deps.session_factory() as session:
        settings_changes.reply_wait(
            session,
            None,
            knowledge_seconds=k.settings.debounce_seconds,
            now=deps.clock(),
            who=settings_changes.Who(),
            **whose,
        )
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/reload")
def reload_knowledge(request: Request) -> Response:
    # Knowledge that wasn't ready is loaded again at once, without the usual wait between tries.
    result = holder_of(request, retry=True).reload()
    # A failed reload is the owner's file needing a fix: 422 with the errors, old version live.
    return _render(request, reload=result, status_code=200 if result.ok else 422)


@router.post("/settings/api-keys")
def create_api_key(request: Request, name: Annotated[str, Form()] = "") -> Response:
    """Make a key and show its secret, this once: the page is rendered here, not redirected to,
    so the secret is never in a URL or the session."""
    deps = request.app.state.deps
    with deps.session_factory() as session:
        try:
            key, secret = api_keys.create(session, workspace_of(request), name, now=deps.clock())
        except ValueError as exc:
            return _render(request, api_key_error=str(exc), status_code=400)
    shown = _render(request, new_key=(key.name, secret))
    shown.headers["Cache-Control"] = "no-store"
    return shown


@router.post("/settings/api-keys/{key_id}/revoke")
def revoke_api_key(request: Request, key_id: int) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        if api_keys.revoke(session, workspace_of(request), key_id, now=deps.clock()) is None:
            return _render(request, api_key_error="There is no such key.", status_code=404)
    return RedirectResponse("/settings#api-keys", status_code=303)


@router.post("/settings/whatsapp/check")
def check_whatsapp(request: Request) -> Response:
    core = request.app.state.deps.core_for(workspace_of(request))
    channel = core.channels.get(webhooks.CHANNEL)
    if channel is None:
        error = "WhatsApp isn't connected, so there is nothing to check."
        return _render(request, error=error, status_code=400)
    # A network call to Meta, so the route is a plain `def`: off the event loop.
    try:
        number = channel.check_number()
    except CheckError as failed:
        return _render(request, whatsapp_check=str(failed), status_code=502)
    return _render(request, whatsapp_check=number)


def category_stats_for(
    session: Session, deps, workspace_id: int = DEFAULT_WORKSPACE_ID, k: Knowledge | None = None
):
    """The categories' modes and readiness, with `k`, the knowledge a call already holds (its
    workspace's live one when left out)."""
    ours = deps.resolved_for(workspace_id)
    return category_stats(
        session,
        k if k is not None else deps.holders.get(workspace_id).current,
        min_decided=ours.auto_ready_min_decided,
        min_unedited_rate=ours.auto_ready_min_unedited_rate,
        workspace_id=workspace_id,
    )


def stage_stats_for(
    session: Session, deps, workspace_id: int = DEFAULT_WORKSPACE_ID, k: Knowledge | None = None
):
    """The stages' template modes and readiness; `k` as for `category_stats_for`."""
    ours = deps.resolved_for(workspace_id)
    return template_sends.stage_stats(
        session,
        k if k is not None else deps.holders.get(workspace_id).current,
        min_decided=ours.auto_ready_min_decided,
        min_unedited_rate=ours.auto_ready_min_unedited_rate,
        workspace_id=workspace_id,
    )


def category_ready(
    session: Session, deps, category_id: str, workspace_id: int, k: Knowledge
) -> bool:
    stats = category_stats_for(session, deps, workspace_id, k)
    return any(c.ready_for_auto for c in stats if c.category_id == category_id)


def stage_ready(session: Session, deps, stage_id: str, workspace_id: int, k: Knowledge) -> bool:
    stats = stage_stats_for(session, deps, workspace_id, k)
    return any(s.ready_for_auto for s in stats if s.stage_id == stage_id)


@dataclass(frozen=True)
class WhatsAppStatus:
    """The panel's facts. Never a token or a secret: only ids, a URL and times."""

    phone_number_id: str
    business_account_id: str | None
    graph_version: str
    webhook_url: str
    last_inbound_at: datetime | None
    last_report_at: datetime | None


def whatsapp_status(
    session: Session, deps, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> WhatsAppStatus | None:
    """How the workspace's WhatsApp is connected, or None when it isn't (the simulator only)."""
    ours = deps.resolved_for(workspace_id)
    if not ours.whatsapp_configured:
        return None
    return WhatsAppStatus(
        phone_number_id=ours.whatsapp_phone_number_id,
        business_account_id=ours.whatsapp_business_account_id,
        graph_version=deps.settings.whatsapp_graph_version,
        webhook_url=webhooks.callback_url(
            deps.settings.public_base_url,
            session.scalar(select(Workspace).where(Workspace.id == workspace_id)),
        ),
        last_inbound_at=session.scalar(
            for_workspace(select(func.max(Message.created_at)), Message, workspace_id).where(
                Message.channel == webhooks.CHANNEL, Message.direction == "in"
            )
        ),
        last_report_at=_last_report_at(session, workspace_id),
    )


# Statuses only Meta's webhook sets: a send itself records "sent", and a failed send stores nothing.
_REPORTED = ("delivered", "read", "failed")


def _last_report_at(session: Session, workspace_id: int) -> datetime | None:
    """When the latest delivery report from Meta happened, by Meta's clock.

    A report for a stored message only updates that message, so look there; a report that came
    before its message waits in `DeliveryReport` until the worker applies or drops it."""
    applied = session.scalar(
        for_workspace(select(func.max(Message.delivery_status_at)), Message, workspace_id).where(
            Message.channel == webhooks.CHANNEL,
            Message.direction == "out",
            Message.delivery_status.in_(_REPORTED),
        )
    )
    waiting = session.scalar(
        for_workspace(select(func.max(DeliveryReport.at)), DeliveryReport, workspace_id).where(
            DeliveryReport.channel == webhooks.CHANNEL
        )
    )
    return max((t for t in (applied, waiting) if t is not None), default=None)


def _render(
    request: Request,
    *,
    error: str | None = None,
    reload: ReloadResult | None = None,
    whatsapp_check: NumberCheck | str | None = None,
    new_key: tuple[str, str] | None = None,
    api_key_error: str | None = None,
    status_code: int = 200,
) -> Response:
    deps = request.app.state.deps
    workspace_id, holder, ours = workspace_of(request), holder_of(request), resolved_of(request)
    knowledge = holder.current
    with deps.session_factory() as session:
        stats = category_stats_for(session, deps, workspace_id, knowledge)
        stage_actions = stage_stats_for(session, deps, workspace_id, knowledge)
        choice = current_choice(session, ours, workspace_id)
        reply_wait = current_wait(session, knowledge.settings.debounce_seconds, workspace_id)
        whatsapp = whatsapp_status(session, deps, workspace_id)
        integration = request.app.state.integration
        events = events_status(session, integration, workspace_id)
        today = deps.clock().date()
        keys = api_keys.all_keys(session, workspace_id)
        claude = claude_accounts.status(
            session, deps.workspace_settings, workspace_id, deps.clock()
        )
        usage = api_keys.usage(
            session,
            workspace_id,
            today - timedelta(days=api_keys.USAGE_DAYS - 1),
            today,
        )
    return request.app.state.templates.TemplateResponse(
        request,
        "settings.html",
        {
            "knowledge_version": knowledge.version,
            "categories": stats,
            "stage_actions": stage_actions,
            "descriptions": {c.id: c.description for c in knowledge.categories},
            "error": error,
            "reload": reload,
            "models": SUPPORTED_MODELS,
            "efforts": EFFORTS,
            "choice": choice,
            "fake_drafter": ours.drafter == "fake",
            "claude": claude,
            "drafting_saved": request.query_params.get("saved") == "drafting",
            "reply_wait": reply_wait,
            "knowledge_wait": knowledge.settings.debounce_seconds,
            "max_wait": MAX_SECONDS,
            "wait_saved": request.query_params.get("saved") == "wait",
            "offerings": holder.offerings_status,
            # Offerings the business's own system sent (BW-130), replacing the folder's.
            "sent_offerings": holder.offerings_sent,
            "sent_problems": holder.sent_problems,
            "refresh_seconds": deps.settings.offerings_refresh_seconds,
            "whatsapp": whatsapp,
            "events": events,
            # Where replies to relay leads go (BW-129): a `Target` (never shown its secret), or
            # None.
            "relay": integration.relay(workspace_id),
            # A `NumberCheck` when Meta answered, the sentence saying why when it didn't.
            "whatsapp_number": whatsapp_check if isinstance(whatsapp_check, NumberCheck) else None,
            "whatsapp_check_error": whatsapp_check if isinstance(whatsapp_check, str) else None,
            "api_keys": keys,
            "api_usage": usage,
            "usage_days": api_keys.USAGE_DAYS,
            "new_key": new_key,
            "api_key_error": api_key_error,
            # Where its stored settings are set, for a workspace that has nothing from .env.
            "own_settings": None
            if workspace_id == DEFAULT_WORKSPACE_ID
            else f"/workspaces/{chosen(request).slug}#settings",
        },
        status_code=status_code,
    )


@dataclass(frozen=True)
class EventsStatus:
    url: str
    # "api": your system set it (BW-129); "settings": stored in the workspace's settings
    # (BW-120); "env": from .env.
    source: str
    last_delivered_at: datetime | None
    # Not delivered yet (due, or waiting to be tried again).
    waiting: int
    # The newest failure among events still waiting, e.g. "HTTP 500".
    last_error: str | None
    dead: list[Event]


def events_status(
    session: Session, integration: Integration, workspace_id: int
) -> EventsStatus | None:
    """How events reach the business's system, or None with no events URL (set over the API, in
    its settings or, for the default workspace, in .env)."""
    target = integration.events(workspace_id)
    if target is None:
        return None
    return EventsStatus(
        url=target.url,
        source=target.source,
        last_delivered_at=session.scalar(
            for_workspace(select(func.max(Event.delivered_at)), Event, workspace_id)
        ),
        waiting=session.scalar(
            for_workspace(select(func.count()), Event, workspace_id)
            .select_from(Event)
            .where(Event.status == "pending")
        ),
        last_error=session.scalar(
            for_workspace(select(Event.last_error), Event, workspace_id)
            .where(Event.status == "pending", Event.last_error.is_not(None))
            .order_by(Event.last_attempt_at.desc())
            .limit(1)
        ),
        dead=list(
            session.scalars(
                for_workspace(select(Event), Event, workspace_id)
                .where(Event.status == "dead")
                .order_by(Event.id.desc())
                .limit(20)
            )
        ),
    )
