"""Dashboard pages. Every route here needs a logged-in session.

This is the frame only: the queue, lead and settings pages arrive in BW-20 and BW-21.
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from wingman_leads.web.auth import require_login

router = APIRouter(dependencies=[Depends(require_login)])


@router.get("/")
def home(request: Request) -> Response:
    deps = request.app.state.deps
    return request.app.state.templates.TemplateResponse(
        request, "home.html", {"knowledge_version": deps.holder.current.version}
    )
