"""The knowledge page: what Wingman knows right now, and the editor for its files.

The page shows the live version and every entry with the id drafts cite (`offering:ev1`), so an
owner can check a draft's citations against it.

The editor (BW-58) opens one file at a time as text, as it is on disk. "Check & save" goes
through `KnowledgeHolder.save`: the folder with the edit must pass the same checks as Reload
before anything is written, and a file changed on disk since it was opened is not overwritten.
Files edited on disk still need Reload on the Settings page. Needs a logged-in session, like
every dashboard page; file contents are never logged.

The versions (BW-59) list the files kept each time a version went live, newest first, and can be
looked up by the knowledge version a draft recorded. One version shows its files against the live
ones; Restore puts them back through `KnowledgeHolder.restore`, checked like a save.
"""

import difflib
import itertools
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from wingman_leads.knowledge.holder import (
    CHANGED_ON_DISK,
    CHANGED_SINCE_OPENED,
    ReloadResult,
)
from wingman_leads.knowledge.loader import FILES, OFFERINGS_FILE
from wingman_leads.knowledge.models import Knowledge, Offering
from wingman_leads.knowledge.versions import KEEP, SavedVersion, VersionLog, as_text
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


HOW = {"start": "Start", "save": "Editor save", "reload": "Reload", "restore": "Restore"}


@dataclass(frozen=True)
class FileDiff:
    name: str
    present: bool  # False: the version didn't have this file
    same: bool  # the same as the live file
    lines: list[tuple[str, str]]  # (css class, line) of a unified diff, live -> this version


@router.get("/knowledge/versions")
def versions_page(request: Request, version: str | None = None) -> Response:
    holder = request.app.state.deps.holder
    restored = request.query_params.get("restored")
    lookup = version.strip() if version else None
    every = _log(request).recent()
    live_files = as_text(holder.live_files)
    rows = [r for r in every if r.version == lookup] if lookup else every
    return request.app.state.templates.TemplateResponse(
        request,
        "knowledge_versions.html",
        {
            "rows": rows,
            "lookup": lookup,
            "live": holder.current.version,
            # Restoring old files repeats them: only the newest copy of the live files is "Live".
            "live_id": next((r.id for r in every if r.files == live_files), None),
            "how": HOW,
            "keep": KEEP,
            "zone": holder.current.settings.zone,
            "restored": restored if restored == holder.current.version else None,
        },
    )


@router.get("/knowledge/versions/{version_id}")
def version_page(request: Request, version_id: int) -> Response:
    return _render_version(request, _kept(request, version_id))


@router.post("/knowledge/versions/{version_id}/restore")
def restore_version(request: Request, version_id: int) -> Response:
    kept = _kept(request, version_id)
    result = request.app.state.deps.holder.restore(kept.files)
    if result.ok:
        return RedirectResponse(f"/knowledge/versions?restored={result.version}", status_code=303)
    # 409 when a file was edited on disk meanwhile; 422 when the files no longer pass.
    status = 409 if result.errors == [CHANGED_ON_DISK] else 422
    return _render_version(request, kept, failed=result, status_code=status)


def _log(request: Request) -> VersionLog:
    return VersionLog(request.app.state.deps.session_factory)


def _kept(request: Request, version_id: int) -> SavedVersion:
    kept = _log(request).get(version_id)
    if kept is None:
        raise HTTPException(status_code=404)
    return kept


def _render_version(
    request: Request,
    kept: SavedVersion,
    *,
    failed: ReloadResult | None = None,
    status_code: int = 200,
) -> Response:
    holder = request.app.state.deps.holder
    diffs = _diffs(as_text(holder.live_files), kept.files)
    return request.app.state.templates.TemplateResponse(
        request,
        "knowledge_version.html",
        {
            "kept": kept,
            "diffs": diffs,
            "is_live": all(d.same for d in diffs),
            "live": holder.current.version,
            "how": HOW,
            "zone": holder.current.settings.zone,
            "failed": failed,
            "from_api": holder.offerings_url,
        },
        status_code=status_code,
    )


def _diffs(live: dict[str, str], kept: dict[str, str]) -> list[FileDiff]:
    diffs = []
    for name in FILES:
        before, after = live.get(name), kept.get(name)
        if before is None and after is None:
            continue
        lines = []
        if before != after:
            diff = difflib.unified_diff(
                (before or "").splitlines(),
                (after or "").splitlines(),
                fromfile=f"live {name}",
                tofile=f"this version's {name}",
                lineterm="",
            )
            # The first two lines are the generated "---"/"+++" headers. Skip just those:
            # a content line such as "-- No refunds" shows up as "--- No refunds".
            for line in itertools.islice(diff, 2, None):
                kind = {"@": "diff-hunk", "+": "diff-add", "-": "diff-del"}.get(line[:1], "")
                lines.append((kind, line))
        diffs.append(FileDiff(name, after is not None, before == after, lines))
    return diffs
