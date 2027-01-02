"""Template drafts on the Setup page (BW-69): draft a missing template, then edit, regenerate,
approve or throw it away.

Drafting is one Claude call, made while the request waits (a few seconds): the business's files are
read as they are now, like a setup run reads them. Every version is kept with the draft (see
`setup_agent.draft_store`). An approved draft is ready to submit to Meta (BW-70); its request body
is shown for businesses that submit templates their own way. Needs the dashboard login.
"""

import json
from typing import Annotated, get_args

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import ValidationError

from wingman_leads.assistant.claude import BudgetReached, ClaudeClient
from wingman_leads.channels.whatsapp_templates import TemplatesFetchError
from wingman_leads.core.drafting import current_choice
from wingman_leads.db.models import TemplateDraft
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, get_in_workspace
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import read_folder
from wingman_leads.knowledge.models import ValueSource
from wingman_leads.settings import ResolvedSettings
from wingman_leads.setup_agent import draft_store, submission
from wingman_leads.setup_agent.drafter import PURPOSES, draft_template, existing_names
from wingman_leads.setup_agent.drafts import (
    COST_NOTE,
    Draft,
    check_draft,
    meta_payload,
    variable_rows,
)
from wingman_leads.setup_agent.service import fetch_offerings
from wingman_leads.web.page_workspace import (
    DASHBOARD,
    KNOWLEDGE,
    holder_of,
    resolved_of,
    workspace_of,
)

router = APIRouter(dependencies=[*DASHBOARD, KNOWLEDGE])

NO_CLAUDE = "Claude isn't set up on this server (DRAFTER is fake), so drafting can't run here."
BUTTON_ROWS = 1  # blank button rows offered on the edit page, after the draft's own


class DraftView:
    """A draft row as the pages show it."""

    def __init__(self, row: TemplateDraft, existing: list[str]):
        self.row = row
        self.draft = Draft.model_validate(row.draft) if row.draft is not None else None
        self.payload = (
            json.dumps(meta_payload(self.draft), ensure_ascii=False, indent=2)
            if self.draft is not None
            else ""
        )
        self.variables = variable_rows(self.draft) if self.draft is not None else []
        self.ready = row.state == draft_store.APPROVED
        self.can_approve = (
            self.draft is not None
            and not self.ready
            and not check_draft(self.draft, draft_store.taken_by_others(existing, row))
        )
        self.submitted = row.state == draft_store.SUBMITTED
        self.with_meta = self.submitted and row.meta_status not in draft_store.CAN_RESUBMIT
        self.recategorised = (
            submission.RECATEGORISED.format(before=self.draft.category, after=row.meta_category)
            if row.meta_category and self.draft is not None
            else None
        )
        self.versions = len(row.history or [])
        self.last_by = (row.history or [{}])[-1].get("by")


def views(session, holder, workspace_id: int) -> list[DraftView]:
    existing = existing_names(read_folder(holder.folder))
    return [DraftView(row, existing) for row in draft_store.current(session, workspace_id)]


@router.post("/setup/drafts")
async def start(request: Request, purpose: Annotated[str, Form()]) -> Response:
    if purpose not in PURPOSES:
        raise HTTPException(status_code=422, detail="Unknown purpose.")
    return await run_in_threadpool(_start, request, purpose)


def _start(request: Request, purpose: str) -> Response:
    deps = request.app.state.deps
    workspace_id, ours = workspace_of(request), resolved_of(request)
    claude = claude_of(deps, workspace_id)
    with deps.session_factory() as session:
        files, body = files_of(holder_of(request), ours)
        choice = current_choice(session, ours, workspace_id)
        run = draft_template(claude, choice, files, purpose, body)
        row = draft_store.start(session, run, deps.clock(), workspace_id=workspace_id)
        return RedirectResponse(f"/setup#draft-{row.id}", status_code=303)


@router.get("/setup/drafts/{did}")
def edit_page(request: Request, did: int) -> Response:
    return _edit(request, did)


@router.get("/setup/drafts/{did}/meta.json")
def meta_json(request: Request, did: int) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        row = _row(request, session, did)
        if row.draft is None:
            raise HTTPException(status_code=404)
        return JSONResponse(meta_payload(Draft.model_validate(row.draft)))


@router.post("/setup/drafts/{did}")
async def save(request: Request, did: int) -> Response:
    form = await request.form()
    return await run_in_threadpool(_save, request, did, form)


def _save(request: Request, did: int, form) -> Response:
    try:
        draft = _from_form(form)
    except ValidationError as exc:
        errors = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
        return _edit(request, did, errors=errors, status_code=422)
    deps = request.app.state.deps
    with deps.session_factory() as session:
        row = _row(request, session, did)
        existing = existing_names(read_folder(holder_of(request).folder))
        try:
            problems = draft_store.edited(
                session, row, draft, existing, deps.clock(), _revision(form.get("revision"))
            )
        except draft_store.Stale as exc:
            return _edit(request, did, errors=[str(exc)], status_code=409)
    if problems:
        return _edit(request, did, saved=True)
    return RedirectResponse(f"/setup#draft-{did}", status_code=303)


@router.post("/setup/drafts/{did}/regenerate")
async def regenerate(request: Request, did: int, note: Annotated[str, Form()] = "") -> Response:
    return await run_in_threadpool(_regenerate, request, did, note.strip())


def _regenerate(request: Request, did: int, note: str) -> Response:
    deps = request.app.state.deps
    workspace_id, ours = workspace_of(request), resolved_of(request)
    claude = claude_of(deps, workspace_id)
    with deps.session_factory() as session:
        row = _row(request, session, did)
        if row.state == draft_store.DISCARDED:
            raise HTTPException(status_code=409, detail=draft_store.DISCARDED_ALREADY)
        revision = row.revision
        files, body = files_of(holder_of(request), ours)
        run = draft_template(
            claude,
            current_choice(session, ours, workspace_id),
            files,
            row.purpose,
            body,
            previous=row.draft,
            note=note or None,
        )
        try:
            draft_store.regenerated(session, row, run, note, deps.clock(), revision)
        except draft_store.Stale as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
    return RedirectResponse(f"/setup#draft-{did}", status_code=303)


@router.post("/setup/drafts/{did}/approve")
def approve(request: Request, did: int, revision: Annotated[str | None, Form()] = None) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        row = _row(request, session, did)
        existing = existing_names(read_folder(holder_of(request).folder))
        errors = draft_store.approve(session, row, existing, deps.clock(), _revision(revision))
    if errors:
        return _edit(request, did, errors=errors, status_code=422)
    return RedirectResponse(f"/setup#draft-{did}", status_code=303)


@router.post("/setup/drafts/{did}/submit")
async def submit(
    request: Request, did: int, revision: Annotated[str | None, Form()] = None
) -> Response:
    return await run_in_threadpool(_submit, request, did, _revision(revision))


def _submit(request: Request, did: int, revision: int | None) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        row = _row(request, session, did)
        source = deps.templates_source_for(workspace_of(request))
        errors = submission.submit(session, row, source, deps.clock(), revision)
    if errors:
        return _edit(request, did, errors=errors, status_code=422)
    return RedirectResponse(f"/setup#draft-{did}", status_code=303)


@router.post("/setup/check-templates")
async def check(request: Request) -> Response:
    """Read the account's templates and apply each submitted draft's status: for when Meta's
    webhook didn't arrive."""
    return await run_in_threadpool(_check, request)


def _check(request: Request) -> Response:
    deps = request.app.state.deps
    workspace_id, holder = workspace_of(request), holder_of(request)
    if not can_submit(deps, workspace_id):
        raise HTTPException(status_code=409, detail=submission.NO_CREDENTIALS)
    source, notifier = deps.templates_source_for(workspace_id), deps.notifier_for(workspace_id)
    with deps.session_factory() as session:
        try:
            decisions = submission.check(session, holder, source, deps.clock(), workspace_id)
        except TemplatesFetchError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from None
        except submission.TemplatesFileNotSaved as exc:
            submission.tell(notifier, deps.settings.public_base_url, exc.decisions)
            raise HTTPException(
                status_code=409, detail=f"Meta's update isn't in templates.yaml yet: {exc}"
            ) from None
    submission.tell(notifier, deps.settings.public_base_url, decisions)
    return RedirectResponse("/setup#drafts-title", status_code=303)


def can_submit(deps, workspace_id: int = DEFAULT_WORKSPACE_ID) -> bool:
    """Wingman can create templates: it has the token and the business account id."""
    source = deps.templates_source_for(workspace_id)
    return source is not None and hasattr(source, "create")


@router.post("/setup/drafts/{did}/discard")
def discard(request: Request, did: int) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        draft_store.discard(session, _row(request, session, did), deps.clock())
    return RedirectResponse("/setup", status_code=303)


def claude_of(deps, workspace_id: int) -> ClaudeClient:
    """The workspace's Claude client, or 409 when it has none or its month's budget is spent."""
    claude = deps.claude_for(workspace_id)
    if claude is None:
        raise HTTPException(status_code=409, detail=NO_CLAUDE)
    try:
        claude.check()
    except BudgetReached as exc:
        raise HTTPException(status_code=409, detail=f"{exc}.") from None
    return claude


def files_of(holder: KnowledgeHolder, ours: ResolvedSettings):
    """A workspace's knowledge files as they are now, and its offerings from `offerings_url`."""
    files = read_folder(holder.folder)
    body, _problems = fetch_offerings(files, ours)
    return files, body


def _revision(value) -> int | None:
    """The draft revision a form was made from, if it says."""
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def _row(request: Request, session, did: int) -> TemplateDraft:
    row = get_in_workspace(session, TemplateDraft, did, workspace_of(request))
    if row is None:
        raise HTTPException(status_code=404)
    return row


def _from_form(form) -> Draft:
    buttons = []
    for kind, text, value in zip(
        form.getlist("button_type"),
        form.getlist("button_text"),
        form.getlist("button_value"),
        strict=False,
    ):
        if not text.strip() and not value.strip():
            continue
        buttons.append(
            {
                "type": kind,
                "text": text.strip(),
                "url": value.strip() if kind == "url" else None,
                "phone_number": value.strip() if kind == "phone_number" else None,
            }
        )
    variables = [
        {"part": part, "key": key, "example": example.strip(), "source": source or None}
        for part, key, example, source in zip(
            form.getlist("var_part"),
            form.getlist("var_key"),
            form.getlist("var_example"),
            form.getlist("var_source"),
            strict=False,
        )
    ]
    return Draft.model_validate(
        {
            "name": form.get("name", "").strip(),
            "language": form.get("language", "").strip(),
            "category": form.get("category", ""),
            "category_reason": form.get("category_reason", "").strip(),
            "header": form.get("header", "").strip(),
            "body": form.get("body", "").strip(),
            "footer": form.get("footer", "").strip(),
            "buttons": buttons,
            "variables": variables,
        }
    )


def _edit(
    request: Request,
    did: int,
    *,
    errors: list[str] | None = None,
    saved: bool = False,
    status_code: int = 200,
) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        row = _row(request, session, did)
        existing = existing_names(read_folder(holder_of(request).folder))
        context = {
            "view": DraftView(row, existing),
            "errors": errors,
            "saved": saved,
            "purposes": PURPOSES,
            "cost_note": COST_NOTE,
            "blank_buttons": BUTTON_ROWS,
            "sources": _SOURCES,
            "can_submit": can_submit(deps, workspace_of(request)),
        }
        return request.app.state.templates.TemplateResponse(
            request, "template_draft.html", context, status_code=status_code
        )


_SOURCES = list(get_args(ValueSource))
