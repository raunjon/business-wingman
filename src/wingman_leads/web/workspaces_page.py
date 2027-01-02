"""The Workspaces page (BW-126): every business on this Wingman, for the host. Make one, change its
own settings, make and revoke its keys, suspend and resume it, as the admin API does
(`web/admin_api.py`), through the same functions of `core/workspaces.py` and `WorkspaceSettings`.

A page here is about the workspace in its URL, whichever one the dashboard shows. A key's secret
and a new workspace's webhook URL are in the answer that made them and never again (rendered, not
redirected to, and never cached). A stored secret is only shown as its hint: a blank box keeps it,
and what was typed in one is never sent back.

Needs a logged-in session: the dashboard's login is the host's.
"""

from dataclasses import dataclass, field
from typing import Annotated, Any, get_args
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from wingman_leads.assistant.models import EFFORTS, SUPPORTED_MODELS
from wingman_leads.core import claude_accounts, workspaces
from wingman_leads.core.api_keys import NAME_MAX as KEY_NAME_MAX
from wingman_leads.core.secrets import SecretsKeyError
from wingman_leads.core.settings_changes import Who
from wingman_leads.core.workspace_settings import NAMES, SECRETS, InvalidSettings
from wingman_leads.db.models import Lead, Workspace
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.workspaces import KnowledgeNotReady
from wingman_leads.settings import ResolvedSettings, Settings, WorkspaceFields
from wingman_leads.web.auth import require_login
from wingman_leads.web.page_workspace import shown
from wingman_leads.web.webhooks import callback_url

router = APIRouter(prefix="/workspaces", dependencies=[Depends(require_login)])

WHO = Who(by="dashboard")

# In a form: a setting's value, the value its box was filled with, and "remove what is stored".
SET, WAS, CLEAR = "set:", "was:", "clear:"


@dataclass(frozen=True)
class Box:
    """One setting on the form."""

    name: str
    label: str
    note: str = ""
    # A choice from a list, or free text.
    choices: tuple[str, ...] = ()

    @property
    def secret(self) -> bool:
        return self.name in SECRETS


GROUPS: tuple[tuple[str, str, tuple[Box, ...]], ...] = (
    (
        "WhatsApp",
        "Its own number on Meta's Cloud API: the first four together, or the token and the "
        "business account id alone to read its templates only.",
        (
            Box("whatsapp_phone_number_id", "Phone number id"),
            Box("whatsapp_access_token", "Access token"),
            Box("whatsapp_app_secret", "App secret"),
            Box("whatsapp_verify_token", "Verify token"),
            Box("whatsapp_business_account_id", "Business account id"),
        ),
    ),
    (
        "Its own system",
        "Where replies to leads its system passed in, and events, are posted. Its system can set "
        "both itself with PUT /api/integration, which wins over these.",
        (
            Box("relay_send_url", "Relay URL"),
            Box("relay_secret", "Relay secret"),
            Box("events_url", "Events URL"),
            Box("events_secret", "Events secret"),
        ),
    ),
    (
        "Knowledge",
        "Its folder is named after its slug. With a repo, the folder follows the repo.",
        (
            Box("knowledge_dir", "Knowledge folder"),
            Box("knowledge_repo", "GitHub repo", "As owner/name."),
            Box("knowledge_branch", "Branch"),
            Box("knowledge_path", "Folder in the repo", "/ for the repo's root."),
            Box("knowledge_github_token", "GitHub token", "Fine-grained, for that repo only."),
            Box("knowledge_webhook_secret", "GitHub webhook secret"),
            Box("knowledge_draft_branch", "Draft branch"),
            Box("knowledge_commit_name", "Commit name"),
            Box("knowledge_commit_email", "Commit email"),
            Box("knowledge_pr_labels", "Pull request labels", "Separated by commas."),
            Box("offerings_api_token", "Offerings API token"),
        ),
    ),
    (
        "Claude",
        "Without a key of its own, its calls are on the host's, up to the cap.",
        (
            Box("anthropic_api_key", "Its own Anthropic API key"),
            Box(
                "host_key_monthly_cap_usd",
                "Monthly cap on the host's key, US dollars",
                "Blank: no cap. 0: nothing.",
            ),
            Box(
                "wingman_model",
                "Starting model",
                "One chosen on its Settings page wins.",
                tuple(m.id for m in SUPPORTED_MODELS),
            ),
            Box("wingman_effort", "Starting effort", choices=tuple(EFFORTS)),
            Box(
                "drafter",
                "Drafts",
                "fake writes none with Claude, to try things out.",
                get_args(WorkspaceFields.model_fields["drafter"].annotation),
            ),
        ),
    ),
    (
        "Alerts and automatic replies",
        "",
        (
            Box("ntfy_topic", "ntfy topic", "Without one, alerts go to the host's."),
            Box("auto_ready_min_decided", "Decided drafts before a category can be automatic"),
            Box("auto_ready_min_unedited_rate", "Share of them sent unedited, 0 to 1"),
        ),
    ),
)


@dataclass(frozen=True)
class Row:
    """A workspace on the list."""

    id: int
    slug: str
    name: str
    status: str
    leads: int
    spent_usd: float
    cap_usd: float | None
    last_activity_at: Any
    knowledge: tuple[str, str]  # (css class of its pill, words)
    channels: tuple[str, str]


@dataclass(frozen=True)
class Typed:
    """What a refused form held, to fill it in again: never a secret."""

    values: dict[str, str] = field(default_factory=dict)
    was: dict[str, str] = field(default_factory=dict)
    cleared: frozenset[str] = frozenset()
    had_secrets: bool = False


@router.get("")
def list_page(request: Request) -> Response:
    return _list(request)


@router.post("")
def create(
    request: Request, slug: Annotated[str, Form()] = "", name: Annotated[str, Form()] = ""
) -> Response:
    """Make a workspace, and show its first key and webhook URL this once."""
    deps = request.app.state.deps
    slug = slug.strip()
    with deps.session_factory() as session:
        try:
            workspace, key, secret = workspaces.create(
                session, deps.workspace_settings, slug, name, {}, who=WHO, now=deps.clock()
            )
        except workspaces.SlugTaken as exc:
            return _list(request, error=str(exc), slug=slug, name=name, status_code=409)
        except ValueError as exc:
            return _list(request, error=str(exc), slug=slug, name=name, status_code=422)
        made = callback_url(deps.settings.public_base_url, workspace)
        return _detail(request, session, workspace, new_key=(key.name, secret), webhook_url=made)


@router.get("/{slug}")
def detail_page(request: Request, slug: str) -> Response:
    with request.app.state.deps.session_factory() as session:
        saved = request.query_params.get("saved") == "settings"
        return _detail(request, session, _find(session, slug), saved=saved)


@router.post("/{slug}/settings")
async def save_settings(request: Request, slug: str) -> Response:
    form = await request.form()
    return await run_in_threadpool(_save_settings, request, slug, form)


def _save_settings(request: Request, slug: str, form) -> Response:
    """Save what the host changed on the form, and only that: a setting someone else changed since
    the page was opened isn't put back."""
    deps = request.app.state.deps
    with deps.session_factory() as session:
        workspace = _find(session, slug)
        changes = _changes(form)
        try:
            deps.workspace_settings.save(session, workspace.id, changes, who=WHO, now=deps.clock())
        except InvalidSettings as exc:
            return _detail(
                request,
                session,
                workspace,
                errors=exc.errors,
                typed=_typed(form, changes),
                status_code=422,
            )
    return RedirectResponse(f"/workspaces/{slug}?saved=settings#settings", status_code=303)


@router.get("/{slug}/keys")
def keys_again(slug: str) -> Response:
    """Back to the page that showed a new key: it isn't kept anywhere, so just its page."""
    return RedirectResponse(f"/workspaces/{quote(slug)}#keys", status_code=303)


@router.post("/{slug}/keys")
def create_key(request: Request, slug: str, name: Annotated[str, Form()] = "") -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        workspace = _find(session, slug)
        try:
            key, secret = workspaces.create_key(session, workspace, name, who=WHO, now=deps.clock())
        except ValueError as exc:
            return _detail(request, session, workspace, key_error=str(exc), status_code=422)
        return _detail(request, session, workspace, new_key=(key.name, secret))


@router.post("/{slug}/keys/{key_id}/revoke")
def revoke_key(request: Request, slug: str, key_id: int) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        workspace = _find(session, slug)
        if workspaces.revoke_key(session, workspace, key_id, who=WHO, now=deps.clock()) is None:
            return _detail(
                request, session, workspace, key_error="There is no such key.", status_code=404
            )
    return RedirectResponse(f"/workspaces/{slug}#keys", status_code=303)


@router.post("/{slug}/suspend")
def suspend(request: Request, slug: str) -> Response:
    return _set_status(request, slug, "suspended")


@router.post("/{slug}/resume")
def resume(request: Request, slug: str) -> Response:
    return _set_status(request, slug, "active")


def _set_status(request: Request, slug: str, status: str) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        workspaces.set_status(session, _find(session, slug), status, who=WHO, now=deps.clock())
    return RedirectResponse(f"/workspaces/{slug}", status_code=303)


def _find(session: Session, slug: str) -> Workspace:
    workspace = workspaces.get(session, slug)
    if workspace is None:
        raise HTTPException(404, "No such workspace")
    return workspace


# ---------------------------------------------------------------- the settings form


def _changes(form) -> dict[str, str | None]:
    """The settings the form changes: a box that isn't as it was filled in, a secret that was
    typed, or one to remove. None clears a setting."""
    changes: dict[str, str | None] = {}
    for name in sorted(NAMES):
        given = form.get(SET + name)
        if given is None:
            continue
        value = str(given).strip()
        if name in SECRETS:
            if value:
                changes[name] = value
            elif form.get(CLEAR + name):
                changes[name] = None
        elif value != str(form.get(WAS + name, "")):
            changes[name] = value or None
    return changes


def _typed(form, changes: dict[str, str | None]) -> Typed:
    plain = NAMES - SECRETS
    return Typed(
        values={n: str(form.get(SET + n, "")) for n in plain},
        was={n: str(form.get(WAS + n, "")) for n in plain},
        cleared=frozenset(n for n in SECRETS & set(changes) if changes[n] is None),
        had_secrets=any(changes[n] is not None for n in SECRETS & set(changes)),
    )


def _boxes(deps, workspace_id: int, stored: dict[str, str], typed: Typed | None) -> list[dict]:
    default = workspace_id == DEFAULT_WORKSPACE_ID
    env = deps.settings
    groups = []
    for title, note, boxes in GROUPS:
        fields = []
        for box in boxes:
            if box.name == "knowledge_dir" and not default:
                continue  # its folder is the one named after its slug
            now = "" if box.secret else _in_box(box.name, stored.get(box.name))
            fallback = getattr(env, box.name) if default else _default_of(box.name)
            if box.secret:
                # The value of the host's own is never shown, only that .env has one.
                unset = "from .env" if default and fallback else "not set"
            else:
                unset = _in_box(box.name, fallback)
            fields.append(
                {
                    "box": box,
                    "value": typed.values.get(box.name, now) if typed and not box.secret else now,
                    "was": typed.was.get(box.name, now) if typed and not box.secret else now,
                    "hint": stored.get(box.name) if box.secret else None,
                    "cleared": bool(typed and box.name in typed.cleared),
                    "unset": unset,
                }
            )
        groups.append({"title": title, "note": note, "fields": fields})
    return groups


def _default_of(name: str) -> Any:
    return ResolvedSettings.model_fields[name].default


def _in_box(name: str, value: Any) -> str:
    """A setting as its box holds it: the repo's root as "/", since a blank box clears one."""
    if value is None:
        return ""
    return "/" if name == "knowledge_path" and str(value) == "" else str(value)


# ---------------------------------------------------------------- the pages


def _list(
    request: Request,
    *,
    error: str | None = None,
    slug: str = "",
    name: str = "",
    status_code: int = 200,
) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        rows = [_row(deps, session, w) for w in shown(session)]
    return request.app.state.templates.TemplateResponse(
        request,
        "workspaces.html",
        {
            "rows": rows,
            "error": error,
            "slug": slug,
            "name": name,
            "slug_max": workspaces.SLUG_MAX,
            "name_max": workspaces.NAME_MAX,
            "host": _host(deps.settings),
        },
        status_code=status_code,
    )


def _row(deps, session: Session, workspace) -> Row:
    spent = claude_accounts.month_spend(
        session, workspace.id, claude_accounts.month_of(deps.clock())
    )
    ours = _resolved(deps, session, workspace.id)
    return Row(
        id=workspace.id,
        slug=workspace.slug,
        name=workspace.name,
        status=workspace.status,
        leads=session.scalar(
            for_workspace(select(func.count()), Lead, workspace.id).select_from(Lead)
        ),
        spent_usd=spent["host"].cost_usd,
        cap_usd=ours.host_key_monthly_cap_usd if ours else None,
        last_activity_at=workspaces.last_activity(session, workspace.id),
        knowledge=_knowledge(deps.holders.peek(workspace.id)),
        channels=_channels(deps, session, workspace.id, ours),
    )


def _resolved(deps, session: Session, workspace_id: int) -> ResolvedSettings | None:
    """The workspace's settings, or None when they can't be read, which must not take the page
    they are put right on down with them."""
    try:
        return deps.workspace_settings.resolve(session, workspace_id)
    except (InvalidSettings, SecretsKeyError):
        return None


def _knowledge(problems: list[str] | None) -> tuple[str, str]:
    if problems is None:
        return "", "Not loaded yet"
    return ("pill-bad", "Not ready") if problems else ("pill-ok", "Ready")


def _channels(deps, session: Session, workspace_id: int, ours) -> tuple[str, str]:
    if ours is None:
        return "pill-bad", "Settings can't be read"
    on = ["WhatsApp"] if ours.whatsapp_configured else []
    if deps.integration.relay(workspace_id, session) is not None:
        on.append("Relay")
    return ("pill-ok", " and ".join(on)) if on else ("pill-warn", "None connected")


def _detail(
    request: Request,
    session: Session,
    workspace: Workspace,
    *,
    new_key: tuple[str, str] | None = None,
    webhook_url: str | None = None,
    key_error: str | None = None,
    errors: list[str] | None = None,
    typed: Typed | None = None,
    saved: bool = False,
    status_code: int = 200,
) -> Response:
    deps = request.app.state.deps
    seen = workspaces.overview(session, deps.workspace_settings, workspace)
    problems = deps.holders.peek(workspace.id)
    if workspace.status == "active":
        try:
            deps.holders.soon(workspace.id)
            problems = []
        except KnowledgeNotReady as exc:
            problems = exc.problems
    response = request.app.state.templates.TemplateResponse(
        request,
        "workspace.html",
        {
            "w": _row(deps, session, workspace),
            "keys": seen.keys,
            "key_name_max": KEY_NAME_MAX,
            "groups": _boxes(deps, workspace.id, seen.settings, typed),
            "can_store_secrets": deps.settings.wingman_secrets_key is not None,
            "is_default": workspace.id == DEFAULT_WORKSPACE_ID,
            "folder": None
            if workspace.id == DEFAULT_WORKSPACE_ID
            else deps.settings.knowledge_root / workspace.slug,
            "problems": problems or [],
            "knowledge": _knowledge(problems),
            "new_key": new_key,
            "webhook_url": webhook_url,
            "key_error": key_error,
            "errors": errors,
            "typed": typed,
            "saved": saved,
        },
        status_code=status_code,
    )
    if new_key is not None:
        response.headers["Cache-Control"] = "no-store"
    return response


def _host(settings: Settings) -> list[tuple[str, str]]:
    """What belongs to the whole server, from `.env`: read-only here, and no secret or address with
    a password in it."""

    def is_set(value) -> str:
        return "set" if value is not None else "not set"

    ntfy = urlsplit(settings.ntfy_url).hostname if settings.ntfy_url else None
    return [
        ("PUBLIC_BASE_URL", settings.public_base_url),
        ("DATABASE_URL", make_url(settings.database_url).get_backend_name()),
        ("KNOWLEDGE_ROOT", str(settings.knowledge_root)),
        ("NTFY_URL", ntfy or "not set"),
        ("SIMULATOR_ENABLED", "on" if settings.simulator_enabled else "off"),
        ("WHATSAPP_GRAPH_VERSION", settings.whatsapp_graph_version),
        ("WORKER_INTERVAL_SECONDS", f"{settings.worker_interval_seconds:g}"),
        ("EVENTS_INTERVAL_SECONDS", f"{settings.events_interval_seconds:g}"),
        ("OFFERINGS_REFRESH_SECONDS", f"{settings.offerings_refresh_seconds:g}"),
        ("KNOWLEDGE_SYNC_SECONDS", f"{settings.knowledge_sync_seconds:g}"),
        ("WINGMAN_ADMIN_KEY", is_set(settings.wingman_admin_key)),
        ("WINGMAN_SECRETS_KEY", is_set(settings.wingman_secrets_key)),
    ]
