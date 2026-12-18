"""The settings page: per-category stats and modes, and live knowledge reload.

Needs a logged-in session, like every dashboard page.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response

from wingman_leads.core.automation import category_stats, set_mode
from wingman_leads.db.base import utcnow
from wingman_leads.knowledge.holder import ReloadResult
from wingman_leads.web.auth import require_login

router = APIRouter(dependencies=[Depends(require_login)])


@router.get("/settings")
def settings_page(request: Request) -> Response:
    return _render(request)


@router.post("/settings/categories/{category_id}/mode")
def change_mode(request: Request, category_id: str, mode: Annotated[str, Form()] = "") -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        try:
            set_mode(session, category_id, mode, k=deps.holder.current, now=utcnow())
        except ValueError as exc:
            return _render(request, error=str(exc), status_code=400)
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/reload")
def reload_knowledge(request: Request) -> Response:
    result = request.app.state.deps.holder.reload()
    # A failed reload is the owner's file needing a fix: 422 with the errors, old version live.
    return _render(request, reload=result, status_code=200 if result.ok else 422)


def _render(
    request: Request,
    *,
    error: str | None = None,
    reload: ReloadResult | None = None,
    status_code: int = 200,
) -> Response:
    deps = request.app.state.deps
    knowledge = deps.holder.current
    with deps.session_factory() as session:
        stats = category_stats(
            session,
            knowledge,
            min_decided=deps.settings.auto_ready_min_decided,
            min_unedited_rate=deps.settings.auto_ready_min_unedited_rate,
        )
    return request.app.state.templates.TemplateResponse(
        request,
        "settings.html",
        {
            "knowledge_version": knowledge.version,
            "categories": stats,
            "descriptions": {c.id: c.description for c in knowledge.categories},
            "error": error,
            "reload": reload,
        },
        status_code=status_code,
    )
