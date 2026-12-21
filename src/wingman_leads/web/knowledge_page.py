"""The knowledge page: what Wingman knows right now, and the editor for its files.

The page shows the live version and every entry with the id drafts cite (`offering:ev1`), so an
owner can check a draft's citations against it.

The editor (BW-58) opens one file at a time as text, as it is on disk. "Check & save" goes
through `KnowledgeHolder.save`: the folder with the edit must pass the same checks as Reload
before anything is written, and a file changed on disk since it was opened is not overwritten.
Files edited on disk still need Reload on the Settings page. Needs a logged-in session, like
every dashboard page; file contents are never logged.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED, ReloadResult
from wingman_leads.knowledge.loader import FILES, OFFERINGS_FILE
from wingman_leads.knowledge.models import Knowledge, Offering
from wingman_leads.web.auth import require_login

router = APIRouter(dependencies=[Depends(require_login)])


@router.get("/knowledge/edit")
def edit_page(request: Request, file: str = FILES[0]) -> Response:
    if file not in FILES:
        raise HTTPException(status_code=404)
    content, opened = request.app.state.deps.holder.read_file(file)
    text = (content or b"").decode("utf-8", errors="replace")
    saved = request.query_params.get("saved")
    return _render_editor(request, file, text, opened, saved=saved)


@router.post("/knowledge/edit")
def save_file(
    request: Request,
    file: Annotated[str, Form()] = "",
    content: Annotated[str, Form()] = "",
    opened: Annotated[str, Form()] = "",
) -> Response:
    if file not in FILES:
        raise HTTPException(status_code=404)
    # Browsers send a textarea's line breaks as CRLF; the files use plain newlines.
    text = content.replace("\r\n", "\n")
    result = request.app.state.deps.holder.save(file, text.encode("utf-8"), opened)
    if result.ok:
        return RedirectResponse(
            f"/knowledge/edit?file={file}&saved={result.version}", status_code=303
        )
    # 409 when someone else's save got there first; 422 when the edit itself doesn't pass.
    status = 409 if result.errors == [CHANGED_SINCE_OPENED] else 422
    return _render_editor(request, file, text, opened, failed=result, status_code=status)


def _render_editor(
    request: Request,
    file: str,
    text: str,
    opened: str,
    *,
    saved: str | None = None,
    failed: ReloadResult | None = None,
    status_code: int = 200,
) -> Response:
    holder = request.app.state.deps.holder
    api_url = holder.offerings_url
    return request.app.state.templates.TemplateResponse(
        request,
        "knowledge_edit.html",
        {
            "files": FILES,
            "file": file,
            "text": text,
            "opened": opened,
            "version": holder.current.version,
            "saved": saved if saved == holder.current.version else None,
            "failed": failed,
            "changed": failed is not None and failed.errors == [CHANGED_SINCE_OPENED],
            # Offerings fetched from an API aren't a file here: they change at the API.
            "from_api": api_url if file == OFFERINGS_FILE and api_url else None,
        },
        status_code=status_code,
    )


@router.get("/knowledge")
def knowledge_page(request: Request) -> Response:
    k: Knowledge = request.app.state.deps.holder.current
    zone = k.settings.zone
    return request.app.state.templates.TemplateResponse(
        request,
        "knowledge.html",
        {
            "k": k,
            "business": [(f"business:{s.id}", s) for s in k.business],
            "offerings": [(f"offering:{o.id}", o, _when(o, zone)) for o in k.offerings],
            "faqs": [(f"faq:{f.id}", f) for f in k.faqs],
            "policies": [(f"policy:{s.id}", s) for s in k.policies],
        },
    )


def _when(offering: Offering, zone) -> str:
    if offering.starts_at is None:
        return ""
    return offering.starts_at.astimezone(zone).strftime("%a %d %b %Y, %H:%M")
