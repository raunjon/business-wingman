"""Which workspace the dashboard shows (BW-126).

The host picks one in the header; it is kept in the signed session, and every page reads and
writes only its rows. A page takes everything that is a workspace's through here: `workspace_of`,
`holder_of` and `resolved_of`, and its channels and Claude from `deps` for `workspace_of(request)`.

**The session is shared by every tab.** A tab left open on workspace A still shows A's rows after
another tab switched to B, and lead ids say nothing about whose they are. So a page of any
workspace but the default says whose it is (a hidden field in its forms, a header on its htmx
requests, `ws` in its poller's URL; no mark means the default's), and `same_workspace` refuses,
before anything is read or written, a request from a page of another workspace than the chosen one.
`/live` answers such a page with a notice instead, and leaves what is typed there alone.

A suspended workspace can be looked at and not changed, as its API keys are refused: resuming it,
and its own settings, are on the Workspaces page, which names its workspace in the URL.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from markupsafe import Markup
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from wingman_leads.core import workspaces
from wingman_leads.db.models import KnowledgeVersion, Lead, SetupProposal, TemplateDraft
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, get_in_workspace
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.workspaces import KnowledgeNotReady
from wingman_leads.settings import ResolvedSettings
from wingman_leads.web.auth import require_login

# Where a page says whose it is: the session's key, a form's field, an htmx request's header.
SESSION_KEY = "workspace"
FIELD = "page_workspace"
HEADER = "X-Wingman-Workspace"
# On a refusal that desk.js shows as a notice: htmx leaves an error's answer out of the page.
REFUSED = "X-Wingman-Refused"

# Its poller names its workspace itself, and is told about a switch in its answer.
_ANSWERS_ITSELF = frozenset({"/live"})


@dataclass(frozen=True)
class Shown:
    """A workspace as the header and the refusal pages name it."""

    id: int
    slug: str
    name: str
    status: str

    @property
    def suspended(self) -> bool:
        return self.status == "suspended"


# The default workspace is there even in a database that has no row for it.
_DEFAULT = Shown(DEFAULT_WORKSPACE_ID, "default", "Default", "active")


class OtherWorkspace(Exception):
    """The request comes from a page of another workspace (`page`) than the chosen one."""

    def __init__(self, page: Shown | None):
        super().__init__("the dashboard is on another workspace")
        self.page = page


class WorkspaceSuspended(Exception):
    """A change on the dashboard in a workspace that is suspended."""


def shown(session: Session) -> list[Shown]:
    """Every workspace, the default first."""
    found = [Shown(w.id, w.slug, w.name, w.status) for w in workspaces.every(session)]
    return found if any(w.id == DEFAULT_WORKSPACE_ID for w in found) else [_DEFAULT, *found]


def every(request: Request) -> list[Shown]:
    """Every workspace, read once a request."""
    found = getattr(request.state, "workspaces", None)
    if found is None:
        with request.app.state.deps.session_factory() as session:
            found = request.state.workspaces = shown(session)
    return found


def chosen(request: Request) -> Shown:
    """The workspace the session is on; the default when it names none there is."""
    kept = getattr(request.state, "chosen_workspace", None)
    if kept is None:
        wanted = request.session.get(SESSION_KEY, DEFAULT_WORKSPACE_ID)
        found = every(request)
        kept = next((w for w in found if w.id == wanted), None) or next(
            w for w in found if w.id == DEFAULT_WORKSPACE_ID
        )
        request.state.chosen_workspace = kept
    return kept


def workspace_of(request: Request) -> int:
    """The id of the workspace a dashboard page is about."""
    return chosen(request).id


def holder_of(request: Request, *, retry: bool = False) -> KnowledgeHolder:
    """The chosen workspace's knowledge, the same one for the whole request. Raises
    `KnowledgeNotReady`, which answers with a page that says why; `retry` tries again first."""
    holder = getattr(request.state, "page_holder", None)
    if holder is None:
        holder = request.app.state.deps.holders.get(workspace_of(request), retry=retry)
        request.state.page_holder = holder
    return holder


def resolved_of(request: Request) -> ResolvedSettings:
    """The chosen workspace's settings, as they are now."""
    return request.app.state.deps.resolved_for(workspace_of(request))


def _is_fragment(request: Request) -> bool:
    """An htmx request for a part of a page: not a boosted link, or Back, which load a whole one."""
    headers = request.headers
    whole = "HX-Boosted" in headers or "HX-History-Restore-Request" in headers
    return "HX-Request" in headers and not whole


async def same_workspace(request: Request) -> None:
    """Refuse what a page of another workspace asks, and changes in a suspended one."""
    now = await run_in_threadpool(chosen, request)
    if request.url.path in _ANSWERS_ITSELF:
        return
    changes = request.method not in ("GET", "HEAD")
    if not changes and not _is_fragment(request):
        return
    page = request.headers.get(HEADER)
    if page is None and changes:
        # Kept by Starlette: the route reads the same form again.
        page = (await request.form()).get(FIELD)
    page = str(page or DEFAULT_WORKSPACE_ID)
    if page != str(now.id):
        raise OtherWorkspace(next((w for w in every(request) if str(w.id) == page), None))
    if changes and now.suspended:
        raise WorkspaceSuspended


def _load_knowledge(request: Request) -> None:
    holder_of(request)


# For the routers of pages about the chosen workspace, in this order: signed in, then whose.
DASHBOARD: list[Any] = [Depends(require_login), Depends(same_workspace)]
# For async routes that use the knowledge: building it can take a while, so off the event loop.
KNOWLEDGE: Any = Depends(_load_knowledge)


# ---------------------------------------------------------------- what the templates use


def _field(request: Request) -> Markup:
    """The hidden field that says whose page a form is on; nothing on the default workspace's."""
    ours = workspace_of(request)
    if ours == DEFAULT_WORKSPACE_ID:
        return Markup("")
    return Markup('<input type="hidden" name="{}" value="{}">').format(FIELD, ours)


def _headers(request: Request) -> Markup:
    """The same for the htmx requests from inside an element."""
    if not request.session.get("logged_in"):
        return Markup("")
    ours = workspace_of(request)
    if ours == DEFAULT_WORKSPACE_ID:
        return Markup("")
    return Markup(' hx-headers=\'{{"{}": "{}"}}\'').format(Markup(HEADER), ours)


def after_switch(path: str) -> str:
    """The page to open in the other workspace, from the one at `path`: the same page, or for one
    about a row (a lead, a version, a draft) the page that lists them."""
    if path in ("/leads", "/overview") or path.startswith("/workspaces"):
        return path
    first = path.split("/")[1]
    return f"/{first}" if first in ("knowledge", "setup", "settings", "simulator") else "/"


TEMPLATE_GLOBALS: dict[str, Callable] = {
    "every_workspace": every,
    "chosen_workspace": chosen,
    "workspace_field": _field,
    "workspace_headers": _headers,
    "after_switch": after_switch,
}


# ---------------------------------------------------------------- the switch

router = APIRouter(dependencies=[Depends(require_login)])


@router.post("/workspace")
def switch(
    request: Request,
    slug: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/",  # noqa: A002 - the form field's name
) -> Response:
    """Show another workspace from now on, in every tab."""
    wanted = by_slug(request, slug)
    if wanted is None:
        raise HTTPException(404, "No such workspace")
    if wanted.id == DEFAULT_WORKSPACE_ID:
        request.session.pop(SESSION_KEY, None)
    else:
        request.session[SESSION_KEY] = wanted.id
    if "HX-Request" in request.headers:
        # From the notice on a page of that workspace: its poller asks again and the page goes on,
        # with what is typed in it.
        return Response(status_code=204, headers={"HX-Trigger": "wingman:changed"})
    return RedirectResponse(_local(next), status_code=303)


def by_slug(request: Request, slug: str) -> Shown | None:
    return next((w for w in every(request) if w.slug == slug), None)


def _local(path: str) -> str:
    """`path` if it is a page here, else the Desk: never another site ("//host", "/\\host")."""
    plain = path.startswith("/") and not path.startswith("//")
    return path if plain and "\\" not in path and path.isprintable() else "/"


def page_path(request: Request) -> str:
    """The page an htmx request or a form came from, as a path here; the Desk when unknown."""
    came = request.headers.get("HX-Current-URL") or request.headers.get("Referer") or ""
    try:
        parts = urlsplit(came)
    except ValueError:
        return "/"
    return _local(parts.path + (f"?{parts.query}" if parts.query else "")) if parts.path else "/"


# ---------------------------------------------------------------- refusals, as pages


def install(app) -> None:
    """The pages that say why a request was refused. After `api.install`, whose own handler goes
    on answering for the API and for every other error."""
    otherwise = app.exception_handlers[StarletteHTTPException]

    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if exc.status_code == 404 and request.method == "GET" and request.scope.get("session"):
            elsewhere = await run_in_threadpool(_whose_row, request)
            if elsewhere is not None:
                return await run_in_threadpool(_row_elsewhere, request, elsewhere)
        return await otherwise(request, exc)

    app.add_exception_handler(StarletteHTTPException, http_error)
    app.add_exception_handler(OtherWorkspace, _other_workspace)
    app.add_exception_handler(WorkspaceSuspended, _suspended)
    app.add_exception_handler(KnowledgeNotReady, _knowledge_not_ready)


def _whose_row(request: Request) -> Shown | None:
    """The workspace other than the chosen one that has the row a page's URL names."""
    if not request.session.get("logged_in") or request.url.path.startswith("/api/"):
        return None
    ids = request.path_params
    wanted: dict[str, tuple[Any, Any]] = {
        "lead_id": (Lead, ids.get("lead_id")),
        "did": (TemplateDraft, ids.get("did")),
        "version_id": (KnowledgeVersion, ids.get("version_id")),
    }
    if request.url.path == "/setup":
        wanted["proposal"] = (SetupProposal, request.query_params.get("proposal"))
    with request.app.state.deps.session_factory() as session:
        for model, given in wanted.values():
            if given is None or not str(given).isdigit():
                continue
            for workspace in every(request):
                if workspace.id == workspace_of(request):
                    continue
                if get_in_workspace(session, model, int(given), workspace.id) is not None:
                    return workspace
    return None


def _row_elsewhere(request: Request, where: Shown) -> Response:
    here = quote(request.url.path) + (f"?{request.url.query}" if request.url.query else "")
    return _page(
        request,
        404,
        title="Not in this workspace",
        text=f"This page is about {where.name}, and the dashboard shows {chosen(request).name}.",
        switch_to=where,
        next=here,
    )


def _other_workspace(request: Request, exc: OtherWorkspace) -> Response:
    if _is_fragment(request):
        # An action has the page's poller ask now, and `/live` answers with the notice and the way
        # back. Not a poll: Knowledge's and Setup's ask on that same event, so each refusal would
        # start the next.
        asks = {} if request.method == "GET" else {"HX-Trigger": "wingman:changed"}
        return Response(status_code=409, headers=asks)
    now = chosen(request)
    whose = exc.page.name if exc.page is not None else "another workspace"
    return _page(
        request,
        409,
        title="Nothing was changed",
        text=f"That page shows {whose}, but the dashboard was switched to {now.name} since it was "
        "opened, maybe in another tab. What you typed is still there if you go back.",
        switch_to=exc.page,
        next=after_switch(urlsplit(page_path(request)).path),
    )


def _suspended(request: Request, exc: WorkspaceSuspended) -> Response:
    now = chosen(request)
    return _page(
        request,
        409,
        title="Nothing was changed",
        text=f"{now.name} is suspended: you can look at it, and change nothing until it is "
        "resumed.",
        instead=(f"/workspaces/{now.slug}", "Open it on the Workspaces page"),
    )


def _knowledge_not_ready(request: Request, exc: KnowledgeNotReady) -> Response:
    now = chosen(request)
    return _page(
        request,
        409,
        title="This workspace's knowledge isn't ready",
        text=f"{now.name}'s knowledge doesn't load or doesn't pass its checks, so this page can't "
        "be shown. Put it right, then load it again.",
        problems=exc.problems,
        reload=not now.suspended,
        instead=(f"/workspaces/{now.slug}", "Open its settings"),
    )


def _page(request: Request, status: int, **context: Any) -> Response:
    if "HX-Request" in request.headers and not _is_fragment(request):
        # htmx doesn't swap in an error: have the browser load the page itself.
        here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return Response(status_code=status, headers={"HX-Redirect": here})
    # Not "link": base.html has a macro of that name, which would win.
    empty = {"problems": [], "switch_to": None, "next": "/", "reload": False, "instead": None}
    # An action on a part of a page says so beside what is typed there. A poll that is refused
    # stays quiet: it would say it again every few seconds.
    notice = _is_fragment(request) and request.method != "GET"
    response = request.app.state.templates.TemplateResponse(
        request,
        "refused_notice.html" if notice else "refused.html",
        {**empty, **context},
        status_code=status,
    )
    if notice:
        response.headers.update({REFUSED: "1", "HX-Retarget": "body", "HX-Reswap": "beforeend"})
    return response
