"""The knowledge page: what Wingman knows right now, and the editor for its files.

The page shows the live version and every entry with the id drafts cite (`offering:ev1`), so an
owner can check a draft's citations against it.

The editor (BW-58) opens one file at a time as text, as it is on disk. "Check & save" goes
through `KnowledgeHolder.save`: the folder with the edit must pass the same checks as Reload
before anything is written, and a file changed on disk since it was opened is not overwritten.
Files edited on disk still need Reload on the Settings page. Needs a logged-in session, like
every dashboard page; file contents are never logged. All of it is about the workspace the
dashboard shows (BW-126).

The Templates page (BW-65) lists the WhatsApp templates in templates.yaml; Refresh reads them from
the account through `templates_refresh.refresh_holder`, which saves the merged file like an edit.

The versions (BW-59) list the files kept each time a version went live, newest first, and can be
looked up by the knowledge version a draft recorded. One version shows its files against the live
ones; Restore puts them back through `KnowledgeHolder.restore`, checked like a save.
"""

import difflib
import itertools
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from wingman_leads.assistant.claude import BUDGET_REACHED
from wingman_leads.channels.whatsapp_templates import FETCH_FAILURES
from wingman_leads.core import draft_try
from wingman_leads.db.models import Lead
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge import forms
from wingman_leads.knowledge.check import RULES_FILE, SIGNALS_FILE, path_notices
from wingman_leads.knowledge.github import commit_url
from wingman_leads.knowledge.holder import (
    CHANGED_ON_DISK,
    CHANGED_SINCE_OPENED,
    ReloadResult,
)
from wingman_leads.knowledge.loader import FILES, OFFERINGS_FILE
from wingman_leads.knowledge.models import Knowledge, Offering, Stage
from wingman_leads.knowledge.templates_refresh import RefreshOutcome, refresh_holder
from wingman_leads.knowledge.versions import KEEP, SavedVersion, VersionLog, as_text
from wingman_leads.setup_agent.submission import meta_reasons
from wingman_leads.web import github_webhook
from wingman_leads.web.page_workspace import (
    DASHBOARD,
    KNOWLEDGE,
    holder_of,
    resolved_of,
    workspace_of,
)

# Its async routes find the knowledge loaded (building it can wait on GitHub).
router = APIRouter(dependencies=[*DASHBOARD, KNOWLEDGE])


@router.get("/knowledge/edit")
def edit_page(request: Request, file: str = FILES[0]) -> Response:
    if file not in FILES:
        raise HTTPException(status_code=404)
    content, opened, from_draft = holder_of(request).read_for_edit(file)
    text = (content or b"").decode("utf-8", errors="replace")
    saved = request.query_params.get("saved")
    return _render_editor(request, file, text, opened, saved=saved, from_draft=from_draft)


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
    result = holder_of(request).edit(file, text.encode("utf-8"), opened)
    if result.ok:
        return RedirectResponse(
            f"/knowledge/edit?file={file}&saved={result.version}", status_code=303
        )
    return _render_editor(request, file, text, opened, failed=result, status_code=_status(result))


def _drafting(request: Request) -> bool:
    """Whether edits go to the draft branch (repo mode, BW-113) rather than live."""
    holder = holder_of(request)
    return holder.repo is not None and holder.drafts is not None


def _saved(request: Request, saved: str | None) -> str | None:
    """The `saved=` version to confirm, if it is still the one the edit made: the live version,
    or in repo mode the draft's."""
    if saved is None:
        return None
    holder = holder_of(request)
    if _drafting(request):
        draft = holder.drafts.view()
        return saved if draft is not None and draft.version == saved else None
    return saved if saved == holder.current.version else None


def _status(result) -> int:
    """409 when someone else's save got there first or GitHub's outcome is unknown; 502 when
    GitHub failed; 422 when the edit itself doesn't pass."""
    if result.errors == [CHANGED_SINCE_OPENED] or getattr(result, "code", None) in (
        "pr_merged",
        "published",
    ):
        return 409
    if getattr(result, "code", None) == "github":
        return 502
    return 422


def _render_editor(
    request: Request,
    file: str,
    text: str,
    opened: str,
    *,
    saved: str | None = None,
    failed: ReloadResult | None = None,
    from_draft: bool = False,
    status_code: int = 200,
) -> Response:
    holder = holder_of(request)
    # In repo mode, where the draft takes its offerings from (BW-113).
    api_url = holder.edit_offerings_url
    return request.app.state.templates.TemplateResponse(
        request,
        "knowledge_edit.html",
        {
            "files": FILES,
            "forms": forms.SPECS,
            "file": file,
            "text": text,
            "opened": opened,
            "version": holder.current.version,
            "saved": _saved(request, saved),
            "drafting": _drafting(request),
            "from_draft": from_draft,
            "failed": failed,
            "changed": failed is not None and failed.errors == [CHANGED_SINCE_OPENED],
            # Offerings fetched from an API aren't a file here: they change at the API.
            "from_api": api_url if file == OFFERINGS_FILE and api_url else None,
            # Nor are offerings the business's own system sends (BW-130).
            "sent": file == OFFERINGS_FILE and holder.offerings_sent is not None,
        },
        status_code=status_code,
    )


@router.get("/knowledge/form")
def form_page(request: Request, file: str = "offerings.yaml") -> Response:
    spec = _spec(file)
    content, opened, from_draft = holder_of(request).read_for_edit(file)
    try:
        rows = forms.rows_of(spec, forms.parse(spec, content), holder_of(request).edit_zone)
    except forms.FormUnavailable as exc:
        return _render_form(request, spec, [], opened, unavailable=str(exc), from_draft=from_draft)
    saved = request.query_params.get("saved")
    return _render_form(request, spec, rows, opened, saved=saved, from_draft=from_draft)


@router.post("/knowledge/form")
async def save_form(request: Request, file: str = "offerings.yaml") -> Response:
    """Add, remove and move buttons redraw the form without saving; Check & save writes the file
    through the same save as the text editor."""
    spec = _spec(file)
    posted = await request.form()
    # The save reads the draft's rows and may fetch the offerings under a lock: off the event loop.
    return await run_in_threadpool(_save_form, request, file, spec, posted)


def _save_form(request: Request, file: str, spec: forms.FormSpec, posted) -> Response:
    opened = str(posted.get("opened", ""))
    action = str(posted.get("action", "save"))
    holder = holder_of(request)
    # In repo mode the form edits the draft's copy of the file when the draft changes it.
    content, current, from_draft = holder.read_for_edit(file)
    rows = forms.rows_from_form(spec, posted)
    try:
        doc = forms.parse(spec, content)
    except forms.FormUnavailable as exc:
        return _render_form(
            request,
            spec,
            rows,
            opened,
            unavailable=str(exc),
            from_draft=from_draft,
            status_code=409,
        )

    if spec.is_list and action != "save":
        verb, _, at = action.partition("-")
        i = int(at) if at.isdigit() else -1
        if verb == "add":
            rows.append(forms.new_row(spec, rows))
        elif verb == "remove" and 0 <= i < len(rows):
            rows.pop(i)
        elif verb == "up" and 0 < i < len(rows):
            rows[i - 1], rows[i] = rows[i], rows[i - 1]
        elif verb == "down" and 0 <= i < len(rows) - 1:
            rows[i], rows[i + 1] = rows[i + 1], rows[i]
        return _render_form(request, spec, rows, opened, from_draft=from_draft)

    if current != opened:
        # Rows are matched to the file by position: against a file changed since the form opened,
        # they would be checked against the wrong entries. Say so, as the save itself would.
        stale = ReloadResult(
            ok=False, version=holder.current.version, errors=[CHANGED_SINCE_OPENED]
        )
        return _render_form(
            request, spec, rows, opened, failed=stale, from_draft=from_draft, status_code=409
        )
    if not forms.check(spec, rows, doc):
        return _render_form(request, spec, rows, opened, from_draft=from_draft, status_code=422)
    # The draft's timezone in repo mode: dates are shown and written in the file's own zone.
    zone = holder.edit_zone
    content = forms.write(spec, rows, doc, zone)
    result = holder.edit(file, content, opened)
    if result.ok:
        return RedirectResponse(
            f"/knowledge/form?file={file}&saved={result.version}", status_code=303
        )
    return _render_form(
        request,
        spec,
        rows,
        opened,
        failed=result,
        from_draft=from_draft,
        status_code=_status(result),
    )


def _spec(file: str) -> forms.FormSpec:
    spec = forms.SPECS.get(file)
    if spec is None:
        raise HTTPException(status_code=404)
    return spec


def _render_form(
    request: Request,
    spec: forms.FormSpec,
    rows: list[forms.Row],
    opened: str,
    *,
    saved: str | None = None,
    failed: ReloadResult | None = None,
    unavailable: str | None = None,
    from_draft: bool = False,
    status_code: int = 200,
) -> Response:
    holder = holder_of(request)
    # In repo mode, where the draft takes its offerings from (BW-113).
    api_url = holder.edit_offerings_url
    return request.app.state.templates.TemplateResponse(
        request,
        "knowledge_form.html",
        {
            "files": FILES,
            "forms": forms.SPECS,
            "file": spec.file,
            "spec": spec,
            "rows": rows,
            "opened": opened,
            "version": holder.current.version,
            "saved": _saved(request, saved),
            "drafting": _drafting(request),
            "from_draft": from_draft,
            "failed": failed,
            "changed": failed is not None and failed.errors == [CHANGED_SINCE_OPENED],
            "unavailable": unavailable,
            "from_api": api_url if spec.file == OFFERINGS_FILE and api_url else None,
            "sent": spec.file == OFFERINGS_FILE and holder.offerings_sent is not None,
        },
        status_code=status_code,
    )


@router.get("/knowledge")
def knowledge_page(request: Request) -> Response:
    return _render_knowledge(request)


@router.post("/knowledge/draft/discard")
def discard_draft(request: Request) -> Response:
    """Delete the draft branch and its record (BW-113). 502 when GitHub didn't delete it."""
    if not _drafting(request):
        raise HTTPException(status_code=404)
    result = holder_of(request).drafts.discard()
    if result.ok:
        return RedirectResponse("/knowledge#knowledge-draft", status_code=303)
    return _render_knowledge(request, discard_failed=result.errors, status_code=502)


@router.post("/knowledge/draft/publish")
def publish_draft(request: Request, title: Annotated[str, Form()] = "") -> Response:
    """Open a pull request from the draft (BW-115). Plain `def`: it syncs and calls GitHub."""
    if not _drafting(request):
        raise HTTPException(status_code=404)
    result = holder_of(request).drafts.publish(title)
    if result.ok:
        return RedirectResponse("/knowledge#knowledge-draft", status_code=303)
    status = {"no_draft": 404, "github": 502}.get(result.code, 409)
    return _render_knowledge(
        request, publish_failed=result.errors, publish_title=title, status_code=status
    )


TRY_LEADS = 50


@router.get("/knowledge/draft/try")
def try_page(request: Request) -> Response:
    if not _drafting(request) or holder_of(request).drafts.view() is None:
        return RedirectResponse("/knowledge#knowledge-draft", status_code=303)
    return _render_try(request)


@router.post("/knowledge/draft/try")
def try_the_draft(
    request: Request,
    lead_id: Annotated[str, Form()] = "",
    message: Annotated[str, Form()] = "",
) -> Response:
    """The reply from the draft knowledge beside the live one (BW-114). Two Claude calls,
    recorded against Wingman itself; nothing else is written."""
    if not _drafting(request):
        raise HTTPException(status_code=404)
    deps = request.app.state.deps
    chosen = int(lead_id) if lead_id.strip().isdigit() else None
    try:
        result = draft_try.try_draft(
            holder_of(request),
            deps.session_factory,
            deps.drafter_for(workspace_of(request)),
            deps.clock(),
            workspace_id=workspace_of(request),
            lead_id=chosen,
            message=None if chosen is not None else message,
        )
    except draft_try.TryRefused as refused:
        status = 404 if refused.code in ("no_draft", "unknown_lead") else 422
        if refused.code in ("draft_failing", BUDGET_REACHED):
            status = 409
        return _render_try(
            request, refused=refused, lead_id=chosen, message=message, status_code=status
        )
    return _render_try(request, result=result, lead_id=chosen, message=message)


def _render_try(
    request: Request,
    *,
    result: "draft_try.TryResult | None" = None,
    refused: "draft_try.TryRefused | None" = None,
    lead_id: int | None = None,
    message: str = "",
    status_code: int = 200,
) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        leads = session.execute(
            for_workspace(
                select(Lead.id, Lead.display_name, Lead.external_id), Lead, workspace_of(request)
            )
            .order_by(Lead.id.desc())
            .limit(TRY_LEADS)
        ).all()
    return request.app.state.templates.TemplateResponse(
        request,
        "knowledge_try.html",
        {
            "leads": leads,
            "lead_id": lead_id,
            "message": message,
            "result": result,
            "refused": refused,
            "fake": resolved_of(request).drafter == "fake",
        },
        status_code=status_code,
    )


@router.get("/knowledge/live")
def knowledge_live(request: Request, s: str = "") -> Response:
    """204 while the page's state `s` is current; otherwise tells htmx to reload the page."""
    if _knowledge_state(request) == s:
        return Response(status_code=204)
    return Response(headers={"HX-Refresh": "true"})


def _knowledge_state(request: Request, draft=None) -> str:
    """What the Knowledge page shows that can change under it: the live version and commit, and
    the draft's last change."""
    holder = holder_of(request)
    if draft is None and _drafting(request):
        draft = holder.drafts.view()
    mark = f"{draft.head_commit}-{draft.updated_at.timestamp()}" if draft is not None else "none"
    pull = holder.drafts.pull() if draft is not None else None
    if pull is not None:
        mark += f"-pr{pull.number}-{pull.state}-{pull.updated_at.timestamp()}"
    if holder.drafts is not None:
        # Wingman's own pull requests (BW-116): opened, updated, merged or closed.
        mark += "".join(
            f"-{c.id}{c.state}{c.updated_at.timestamp()}" for c in holder.drafts.changes()
        )
    return f"{holder.current.version}.{holder.live_commit or 'folder'}.{mark}"


@dataclass(frozen=True)
class DraftFileLines:
    name: str
    conflict: bool
    lines: list[tuple[str, str]]  # (css class, line) of the live -> draft diff


def _render_knowledge(
    request: Request,
    *,
    discard_failed: list[str] | None = None,
    publish_failed: list[str] | None = None,
    publish_title: str = "",
    status_code: int = 200,
) -> Response:
    holder = holder_of(request)
    k: Knowledge = holder.current
    live_files = holder.live_files
    zone = k.settings.zone
    drafting = _drafting(request)
    draft = holder.drafts.view() if drafting else None
    draft_files = [
        DraftFileLines(f.name, f.conflict, _diff_lines(f.diff.splitlines()[2:]))
        for f in (draft.files if draft is not None else [])
    ]
    return request.app.state.templates.TemplateResponse(
        request,
        "knowledge.html",
        {
            "k": k,
            "business": [(f"business:{s.id}", s) for s in k.business],
            "offerings": [(f"offering:{o.id}", o, _when(o, zone)) for o in k.offerings],
            "faqs": [(f"faq:{f.id}", f) for f in k.faqs],
            "policies": [(f"policy:{s.id}", s) for s in k.policies],
            "path_steps": _path_steps(k),
            "path_notices": path_notices(k),
            "ad_offerings": {o.id: o.name for o in k.offerings},
            "sent_offerings": holder_of(request).offerings_sent,
            "signals_file": SIGNALS_FILE in live_files,
            "rules_file": RULES_FILE in live_files,
            "repo": holder_of(request).repo_status,
            "commit_url": commit_url,
            "webhook": _webhook(request),
            "drafting": drafting,
            "draft": draft,
            "draft_files": draft_files,
            "forms": forms.SPECS,
            "discard_failed": discard_failed,
            "publish_failed": publish_failed,
            "publish_title": publish_title,
            "pull": holder.drafts.pull() if draft is not None else None,
            "published": holder.drafts.last_published() if drafting and draft is None else None,
            "changes": holder.drafts.changes() if drafting else [],
            "state": _knowledge_state(request, draft),
        },
        status_code=status_code,
    )


def _webhook(request: Request) -> dict | None:
    """What setting up GitHub's webhook needs (BW-112); None outside repo mode."""
    deps = request.app.state.deps
    if holder_of(request).repo is None:
        return None
    return {
        "configured": resolved_of(request).knowledge_webhook_secret is not None,
        "url": deps.settings.public_base_url.rstrip("/") + github_webhook.PATH,
        "events": github_webhook.EVENTS,
        "delivery": github_webhook.last_delivery(request.app, workspace_of(request)),
    }


_EVENT_WORDS = {
    "first_message": "the lead's first message",
    "payment_received": "payment received",
    "cancelled": "cancelled",
}


@dataclass(frozen=True)
class PathStep:
    stage: Stage
    starts: str
    facts: str


def _path_steps(k: Knowledge) -> list[PathStep]:
    """path.yaml's stages as the owner reads them: when each starts and what the lead must know."""
    if k.path is None:
        return []
    steps = []
    for index, stage in enumerate(k.path.stages):
        before = k.path.stages[index - 1].name if index else "the previous step"
        event = stage.when.event
        if event is None:
            signals = ", ".join(s.replace("_", " ") for s in stage.when.signals)
            starts = f"the lead shows: {signals}"
        elif event == "template_sent":
            starts = f"{before}'s template is sent"
        elif event == "outcome_positive":
            starts = f"{before} went well"
        else:
            starts = _EVENT_WORDS.get(event, f"event {event}")
        facts = ", ".join(
            f.removeprefix("offering.").replace("_", " ") for f in stage.required_facts
        )
        steps.append(PathStep(stage, starts, facts))
    return steps


NO_TEMPLATE_CREDENTIALS = (
    "Wingman can't read your templates from WhatsApp: set WHATSAPP_ACCESS_TOKEN and "
    "WHATSAPP_BUSINESS_ACCOUNT_ID in .env and restart Wingman."
)
# A workspace other than the default has nothing from .env.
ITS_TEMPLATE_CREDENTIALS = (
    "Wingman can't read this workspace's templates from WhatsApp: set WHATSAPP_ACCESS_TOKEN and "
    "WHATSAPP_BUSINESS_ACCOUNT_ID in its settings, on the Workspaces page."
)


def _no_credentials(request: Request) -> str:
    default = workspace_of(request) == DEFAULT_WORKSPACE_ID
    return NO_TEMPLATE_CREDENTIALS if default else ITS_TEMPLATE_CREDENTIALS


@router.get("/knowledge/templates")
def templates_page(request: Request) -> Response:
    return _render_templates(request)


@router.post("/knowledge/templates/refresh")
def refresh_templates(request: Request) -> Response:
    # Plain `def`: it reads every page from Meta, then saves under the holder's lock.
    source = request.app.state.deps.templates_source_for(workspace_of(request))
    if source is None:
        return _render_templates(
            request,
            RefreshOutcome(ok=False, errors=[_no_credentials(request)]),
            status_code=409,
        )
    outcome = refresh_holder(holder_of(request), source)
    # 502 when WhatsApp didn't list them (or GitHub failed); 422 when the merged file didn't
    # pass the checks.
    if outcome.ok:
        status = 200
    elif any(e in FETCH_FAILURES.values() for e in outcome.errors) or outcome.code == "github":
        status = 502
    elif outcome.code in ("pending", "conflict") or outcome.errors == [CHANGED_SINCE_OPENED]:
        status = 409
    else:
        status = 422
    return _render_templates(request, outcome, status_code=status)


def _render_templates(
    request: Request, outcome: RefreshOutcome | None = None, *, status_code: int = 200
) -> Response:
    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    k: Knowledge = holder_of(request).current
    with deps.session_factory() as session:
        reasons = meta_reasons(session, workspace_id)
    return request.app.state.templates.TemplateResponse(
        request,
        "knowledge_templates.html",
        {
            "templates": k.templates,
            "reasons": reasons,
            "version": k.version,
            "can_refresh": deps.templates_source_for(workspace_id) is not None,
            "no_credentials": _no_credentials(request),
            "outcome": outcome,
            "summary": outcome.report.summary() if outcome and outcome.report else [],
        },
        status_code=status_code,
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
    holder = holder_of(request)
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
            "restored": _saved(request, restored),
            "drafting": _drafting(request),
        },
    )


@router.get("/knowledge/versions/{version_id}")
def version_page(request: Request, version_id: int) -> Response:
    return _render_version(request, _kept(request, version_id))


@router.post("/knowledge/versions/{version_id}/restore")
def restore_version(request: Request, version_id: int) -> Response:
    kept = _kept(request, version_id)
    result = holder_of(request).edit_restore(kept.files)
    if result.ok:
        return RedirectResponse(f"/knowledge/versions?restored={result.version}", status_code=303)
    # 409 when a file was edited on disk meanwhile; 502 when GitHub failed (repo mode); 422 when
    # the files no longer pass.
    if result.errors == [CHANGED_ON_DISK]:
        status = 409
    elif result.code == "github":
        status = 502
    else:
        status = 422
    return _render_version(request, kept, failed=result, status_code=status)


def _log(request: Request) -> VersionLog:
    return VersionLog(request.app.state.deps.session_factory, workspace_of(request))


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
    holder = holder_of(request)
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
            "drafting": _drafting(request),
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
            lines = _diff_lines(itertools.islice(diff, 2, None))
        diffs.append(FileDiff(name, after is not None, before == after, lines))
    return diffs


def _diff_lines(lines) -> list[tuple[str, str]]:
    """A unified diff's lines (headers left out) with the css class each is shown in."""
    return [
        ({"@": "diff-hunk", "+": "diff-add", "-": "diff-del"}.get(line[:1], ""), line)
        for line in lines
    ]
