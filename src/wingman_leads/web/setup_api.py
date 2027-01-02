"""The setup agent and template drafts on the messaging API (BW-89): onboard a business as the
Setup page does.

Everything here is the calling key's workspace's (BW-124): its files, proposals, drafts and spend,
on its own Claude key or the host's. Once its month's budget on the host's key is spent, a run
and a template draft answer `409 budget_reached` (BW-125).

Runs: `POST /api/setup/runs` starts the page's own job in the background (one run at a time in
each workspace) and
answers 202 with the run's id; `GET /api/setup/runs/{id}` gives its state and, once done, its
proposal. Runs are remembered in memory (Wingman is one process), the proposals they make in the
database: `GET /api/setup/proposals/{id}` reads one any time. Each change is approved or rejected
through `setup_agent.review`, as the page's buttons are: checked with everything live, kept as a
version, and refused once the proposal is out of date or not the latest.

Template drafts go through `setup_agent.draft_store` and `submission` exactly as the page's: the
same checks against Meta's rules, revisions so an old copy can't overwrite a newer one, and
`copy_for_meta`, the request body the page shows as "Copy for Meta".

Claude's spend for a run, a draft and a regeneration is recorded against the calling key. A run
that finishes sends `setup.proposal_ready`; Meta's decision on a submitted draft sends
`template.status_changed`. Auth and error shape are the messaging API's (`web/api.py`).
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from wingman_leads.assistant.claude import BudgetReached, ClaudeClient
from wingman_leads.channels.whatsapp_templates import TemplatesFetchError
from wingman_leads.core.drafting import current_choice
from wingman_leads.db.models import SetupProposal, TemplateDraft
from wingman_leads.db.scope import get_in_workspace
from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED, KnowledgeHolder
from wingman_leads.knowledge.loader import read_folder
from wingman_leads.setup_agent import draft_store, review, submission
from wingman_leads.setup_agent.drafter import PURPOSES, draft_template, existing_names
from wingman_leads.setup_agent.drafts import COST_NOTE, Draft, check_draft, meta_payload
from wingman_leads.web import setup_page
from wingman_leads.web.api import (
    MAX_TEXT,
    PREFIX,
    ApiError,
    ErrorBody,
    budget_reached,
    holder_of,
    needs,
    resolved_of,
    workspace_of,
)
from wingman_leads.web.knowledge_api import PullOut, _pull_out
from wingman_leads.web.template_drafts import can_submit, files_of

router = APIRouter(prefix=f"{PREFIX}/setup", dependencies=[needs("knowledge")])

_AUTH = {401: {"model": ErrorBody, "description": "Missing or wrong API key."}}
_NO_CLAUDE = {
    409: {
        "model": ErrorBody,
        "description": "`no_claude`: Claude isn't set up on this server. "
        "`budget_reached`: this month's budget on the host's Claude key is spent.",
    }
}
Purpose = Literal[tuple(PURPOSES)]  # type: ignore[valid-type]


# ---------------------------------------------------------------- runs and proposals


class Item(BaseModel):
    id: str = Field(description="`template:<name>:<language>`, or `path`.")
    kind: Literal["template", "path"]
    file: str
    title: str
    reason: str
    diff: str = Field(description="A unified diff of the file, live -> proposed.")
    state: Literal["open", "approved", "rejected"]
    purpose: str | None = None
    variables: list[dict[str, str | None]] = Field(
        default_factory=list, description="A template's values: `part`, `key`, `source`."
    )
    stage_reasons: dict[str, str] = Field(
        default_factory=dict, description="The path's stages, each with its reason."
    )


class Missing(BaseModel):
    purpose: str
    state: str = Field(description="`missing`, or `not_approved` on WhatsApp.")
    templates: list[str]


class ProposalOut(BaseModel):
    id: int
    created_at: datetime
    model: str | None
    summary: str
    error: str | None = Field(description="Why the run made no proposal; null when it did.")
    cost_usd: float | None
    latest: bool = Field(description="Only the latest proposal can be decided on.")
    out_of_date: bool = Field(
        description="A knowledge file changed other than through its own approvals: its "
        "changes can't be approved; run setup again."
    )
    items: list[Item]
    missing: list[Missing] = Field(description="The templates the path still needs.")
    problems: list[str]
    pulls: list[PullOut] = Field(
        default_factory=list,
        description="With `KNOWLEDGE_REPO` set, in an approval's answer: the pull requests it "
        "opened or added to (kinds `setup_templates` and `setup_path`). The approved files go "
        "live when those are merged.",
    )


class RunOut(BaseModel):
    id: str
    state: Literal["running", "done", "failed"]
    started_at: datetime
    finished_at: datetime | None
    failure: str | None = Field(description="Why a failed run ended without a proposal.")
    proposal: ProposalOut | None


_DECIDE = {
    **_AUTH,
    404: {"model": ErrorBody, "description": "`proposal_not_found`, `item_not_found`."},
    409: {
        "model": ErrorBody,
        "description": "`not_latest`, `out_of_date` (a file changed since; run setup again), "
        "`already_decided` (with `item`).",
    },
    422: {
        "model": ErrorBody,
        "description": "`invalid_knowledge`: the change doesn't pass the checks with everything "
        "live (`problems`); nothing written.",
    },
}


@router.post(
    "/runs",
    status_code=202,
    response_model=RunOut,
    responses={
        **_AUTH,
        409: {
            "model": ErrorBody,
            "description": "`no_claude`; `budget_reached`; `already_running`: one run at a time in "
            "a workspace (with `run_id` when it is known).",
        },
    },
    summary="Start a setup run",
    description="As Run on the Setup page: the templates are read from WhatsApp when the "
    "account is set up, then the agent reads the knowledge folder and proposes. Its spend "
    "counts against your key; `setup.proposal_ready` is sent when it finishes.",
)
def start_run(request: Request) -> RunOut:
    deps = request.app.state.deps
    _claude(request)
    workspace_id = workspace_of(request)
    runner = request.app.state.setup_runners.of(workspace_id)
    run = setup_page.start(deps, runner, request.state.api_key.id, workspace_id)
    if run is None:
        going = runner.current
        raise ApiError(
            409,
            "already_running",
            "A setup run is going already; wait for it.",
            extra={"run_id": going.id if going is not None and going.state == "running" else None},
        )
    return _run(request, run)


@router.get(
    "/runs/{run_id}",
    response_model=RunOut,
    responses={**_AUTH, 404: {"model": ErrorBody, "description": "`run_not_found`."}},
    summary="A run's state, then its proposal",
    description="Runs are remembered until Wingman restarts (the last 20); their proposals "
    "stay at `GET /api/setup/proposals/{id}`.",
)
def get_run(request: Request, run_id: str) -> RunOut:
    run = request.app.state.setup_runners.of(workspace_of(request)).get(run_id)
    if run is None:
        raise ApiError(404, "run_not_found", "No setup run with this id since Wingman started.")
    return _run(request, run)


@router.get(
    "/proposals/{proposal_id}",
    response_model=ProposalOut,
    responses={**_AUTH, 404: {"model": ErrorBody, "description": "`proposal_not_found`."}},
    summary="One setup proposal",
)
def get_proposal(request: Request, proposal_id: int) -> ProposalOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        return _proposal(
            session, holder_of(request), _row(session, workspace_of(request), proposal_id)
        )


@router.post(
    "/proposals/{proposal_id}/items/{item}/approve",
    response_model=ProposalOut,
    responses=_DECIDE,
    summary="Approve one change",
    description="Saved like an editor save: checked with everything already live, kept as a "
    "version and live at once.",
)
def approve_item(request: Request, proposal_id: int, item: str) -> ProposalOut:
    return _decide(request, proposal_id, review.approve, [item])


@router.post(
    "/proposals/{proposal_id}/items/{item}/reject",
    response_model=ProposalOut,
    responses=_DECIDE,
    summary="Reject one change",
)
def reject_item(request: Request, proposal_id: int, item: str) -> ProposalOut:
    return _decide(request, proposal_id, review.reject, [item])


@router.post(
    "/proposals/{proposal_id}/approve-all",
    response_model=ProposalOut,
    responses=_DECIDE,
    summary="Approve every change still open",
)
def approve_all(request: Request, proposal_id: int) -> ProposalOut:
    return _decide(request, proposal_id, review.approve, None)


def _decide(request: Request, pid: int, action, ids: list[str] | None) -> ProposalOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        row = _row(session, workspace_of(request), pid)
        if row.error:
            raise ApiError(404, "item_not_found", "This run made no proposal.")
        if ids is None:
            ids = review.open_ids(row)
        else:
            found = {c.id: c for c in review.changes(row)}
            change = found.get(ids[0])
            if change is None:
                raise ApiError(404, "item_not_found", "The proposal has no item with this id.")
            if change.state != review.OPEN:
                raise ApiError(
                    409,
                    "already_decided",
                    f"This change was {change.state} already.",
                    extra={"item": _item(change).model_dump()},
                )
        outcome = action(session, row, holder_of(request), ids, deps.clock())
        if not outcome.ok:
            errors = set(outcome.errors)
            if outcome.code == "github":
                raise ApiError(502, "github_failed", " ".join(outcome.errors))
            if outcome.code in ("pending", "conflict"):
                raise ApiError(409, outcome.code, outcome.errors[0])
            if review.NOT_LATEST in errors:
                raise ApiError(409, "not_latest", review.NOT_LATEST)
            if errors & {review.OUT_OF_DATE, CHANGED_SINCE_OPENED}:
                raise ApiError(409, "out_of_date", review.OUT_OF_DATE)
            raise ApiError(
                422,
                "invalid_knowledge",
                "The change doesn't pass the checks with everything live, so nothing was written.",
                extra={"problems": outcome.errors, "item": outcome.change},
            )
        session.refresh(row)
        out = _proposal(session, holder_of(request), row)
        out.pulls = [_pull_out(p) for p in outcome.pulls]
        return out


def _run(request: Request, run: setup_page.RunState) -> RunOut:
    deps = request.app.state.deps
    proposal = None
    if run.proposal_id is not None:
        with deps.session_factory() as session:
            row = get_in_workspace(session, SetupProposal, run.proposal_id, workspace_of(request))
            proposal = _proposal(session, holder_of(request), row) if row is not None else None
    return RunOut(
        id=run.id,
        state=run.state,
        started_at=run.started_at,
        finished_at=run.finished_at,
        failure=run.failure,
        proposal=proposal,
    )


def _row(session, workspace_id: int, pid: int) -> SetupProposal:
    row = get_in_workspace(session, SetupProposal, pid, workspace_id)
    if row is None:
        raise ApiError(404, "proposal_not_found", "No setup proposal with this id.")
    return row


def _proposal(session, holder: KnowledgeHolder, row: SetupProposal) -> ProposalOut:
    newest = review.latest(session, row.workspace_id)
    latest = newest is not None and newest.id == row.id
    changes = review.changes(row) if not row.error else []
    return ProposalOut(
        id=row.id,
        created_at=row.created_at,
        model=row.model,
        summary=row.summary or "",
        error=row.error,
        cost_usd=row.cost_usd,
        latest=latest,
        out_of_date=latest and bool(changes) and review.out_of_date(row, holder),
        items=[_item(c) for c in changes],
        missing=[
            Missing(purpose=g["purpose"], state=g["state"], templates=list(g["templates"]))
            for g in row.gaps or []
        ],
        problems=list(row.problems or []),
    )


def _item(c: review.Change) -> Item:
    return Item(
        id=c.id,
        kind="template" if c.is_template else "path",
        file=c.file,
        title=c.title,
        reason=c.reason,
        diff=c.diff,
        state=c.state,
        purpose=c.purpose,
        variables=[{"part": p, "key": k, "source": s} for p, k, s in c.variables],
        stage_reasons=dict(c.stage_reasons),
    )


# ---------------------------------------------------------------- template drafts


class DraftOut(BaseModel):
    id: int
    purpose: str
    state: Literal["draft", "approved", "submitted", "discarded"]
    revision: int = Field(description="Pass it back on a change, so an old copy can't win.")
    draft: Draft | None = Field(description="Null when the agent couldn't write one (`error`).")
    problems: list[str] = Field(description="Against Meta's rules; approve needs none.")
    can_approve: bool
    error: str | None
    note: str | None = Field(description="The note the last regeneration was asked with.")
    copy_for_meta: dict[str, Any] | None = Field(
        description='The request body Meta takes, as the page\'s "Copy for Meta".'
    )
    meta_id: str | None
    meta_status: str | None = Field(
        description="Meta's review: `pending`, `approved`, `rejected`, `paused`, `disabled`."
    )
    meta_reason: str | None
    meta_category: str | None = Field(description="Set when Meta changed the category.")
    recategorised: str | None
    submitted_at: datetime | None
    decided_at: datetime | None
    cost_usd: float | None
    versions: int
    last_by: str | None = Field(description="`agent` or `owner`: who made the current version.")
    created_at: datetime
    updated_at: datetime


class DraftList(BaseModel):
    drafts: list[DraftOut] = Field(description="Not thrown away, newest first.")
    cost_note: str
    can_submit: bool = Field(description="Wingman has the WhatsApp credentials to submit.")


class NewDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: Purpose = Field(description=f"One of: {', '.join(PURPOSES)}.")  # type: ignore[valid-type]
    note: str | None = Field(None, max_length=MAX_TEXT, description="What to keep in mind.")


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int | None = Field(
        None, description="The draft's revision you saw; a newer one answers 409 `changed`."
    )


class EditBody(Revision):
    draft: Draft


class RegenerateBody(Revision):
    note: str | None = Field(None, max_length=MAX_TEXT)


class CheckResult(BaseModel):
    decisions: list[dict[str, Any]] = Field(
        description="The submitted drafts Meta decided on: `draft_id`, `name`, `status`, `reason`."
    )


_DID = Annotated[int, Path(description="The draft's id.")]
_STALE = {
    "model": ErrorBody,
    "description": "`changed`: the draft changed since that revision, was thrown away, or is "
    "with WhatsApp; `keep_identity`: a submitted template keeps its name and language.",
}


@router.get(
    "/template-drafts", response_model=DraftList, responses=_AUTH, summary="The template drafts"
)
def list_drafts(request: Request) -> DraftList:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        existing = _existing(request)
        return DraftList(
            drafts=[
                _draft(r, existing) for r in draft_store.current(session, workspace_of(request))
            ],
            cost_note=COST_NOTE,
            can_submit=can_submit(deps, workspace_of(request)),
        )


@router.post(
    "/template-drafts",
    status_code=201,
    response_model=DraftOut,
    responses={**_AUTH, **_NO_CLAUDE},
    summary="Draft a template for a purpose",
    description="One Claude call, made while the request waits (a few seconds); its spend "
    "counts against your key.",
)
def create_draft(request: Request, body: NewDraft) -> DraftOut:
    deps, claude = request.app.state.deps, _claude(request)
    with deps.session_factory() as session:
        files, offerings = files_of(holder_of(request), resolved_of(request))
        run = draft_template(
            claude,
            current_choice(session, resolved_of(request), workspace_of(request)),
            files,
            body.purpose,
            offerings,
            note=(body.note or "").strip() or None,
        )
        row = draft_store.start(
            session, run, deps.clock(), request.state.api_key.id, workspace_of(request)
        )
        return _draft(row, _existing(request))


@router.get(
    "/template-drafts/{draft_id}",
    response_model=DraftOut,
    responses={**_AUTH, 404: {"model": ErrorBody, "description": "`draft_not_found`."}},
    summary="One template draft",
)
def get_draft(request: Request, draft_id: _DID) -> DraftOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        return _draft(_draft_row(session, workspace_of(request), draft_id), _existing(request))


@router.put(
    "/template-drafts/{draft_id}",
    response_model=DraftOut,
    responses={
        **_AUTH,
        404: {"model": ErrorBody, "description": "`draft_not_found`."},
        409: _STALE,
    },
    summary="Save your own version",
    description="Saved even with problems against Meta's rules (they are in `problems`); it is a "
    "draft again until approved.",
)
def edit_draft(request: Request, draft_id: _DID, body: EditBody) -> DraftOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        row = _draft_row(session, workspace_of(request), draft_id)
        existing = _existing(request)
        try:
            draft_store.edited(session, row, body.draft, existing, deps.clock(), body.revision)
        except draft_store.Stale as exc:
            raise _stale(exc) from None
        return _draft(row, existing)


@router.post(
    "/template-drafts/{draft_id}/regenerate",
    response_model=DraftOut,
    responses={
        **_AUTH,
        404: {"model": ErrorBody, "description": "`draft_not_found`."},
        409: {**_STALE, "description": _STALE["description"] + " `no_claude`; `budget_reached`."},
    },
    summary="Ask the agent for a new version",
    description="With a note on what to change. Its spend counts against your key, whether or "
    "not the new version can still be kept.",
)
def regenerate_draft(request: Request, draft_id: _DID, body: RegenerateBody) -> DraftOut:
    deps, claude = request.app.state.deps, _claude(request)
    with deps.session_factory() as session:
        row = _draft_row(session, workspace_of(request), draft_id)
        if row.state == draft_store.DISCARDED:
            raise ApiError(409, "changed", draft_store.DISCARDED_ALREADY)
        revision = body.revision if body.revision is not None else row.revision
        files, offerings = files_of(holder_of(request), resolved_of(request))
        note = (body.note or "").strip()
        run = draft_template(
            claude,
            current_choice(session, resolved_of(request), workspace_of(request)),
            files,
            row.purpose,
            offerings,
            previous=row.draft,
            note=note or None,
        )
        try:
            draft_store.regenerated(
                session, row, run, note, deps.clock(), revision, request.state.api_key.id
            )
        except draft_store.Stale as exc:
            raise _stale(exc) from None
        return _draft(row, _existing(request))


@router.post(
    "/template-drafts/{draft_id}/approve",
    response_model=DraftOut,
    responses={
        **_AUTH,
        404: {"model": ErrorBody, "description": "`draft_not_found`."},
        409: _STALE,
        422: {"model": ErrorBody, "description": "`has_problems` (with `problems`)."},
    },
    summary="Mark it ready to submit",
)
def approve_draft(request: Request, draft_id: _DID, body: Revision | None = None) -> DraftOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        row = _draft_row(session, workspace_of(request), draft_id)
        existing = _existing(request)
        revision = body.revision if body is not None else None
        errors = draft_store.approve(session, row, existing, deps.clock(), revision)
        if errors == [draft_store.HAS_PROBLEMS]:
            raise ApiError(
                422, "has_problems", errors[0], extra={"problems": list(row.problems or [])}
            )
        if errors:
            raise ApiError(409, "changed", errors[0])
        return _draft(row, existing)


@router.post(
    "/template-drafts/{draft_id}/discard",
    response_model=DraftOut,
    responses={**_AUTH, 404: {"model": ErrorBody, "description": "`draft_not_found`."}},
    summary="Throw it away",
)
def discard_draft(request: Request, draft_id: _DID) -> DraftOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        row = _draft_row(session, workspace_of(request), draft_id)
        draft_store.discard(session, row, deps.clock())
        return _draft(row, _existing(request))


@router.post(
    "/template-drafts/{draft_id}/submit",
    response_model=DraftOut,
    responses={
        **_AUTH,
        404: {"model": ErrorBody, "description": "`draft_not_found`."},
        409: {
            "model": ErrorBody,
            "description": "`no_credentials`; `not_approved`; `changed` (see the edit).",
        },
        422: {"model": ErrorBody, "description": "`meta_refused`: Meta's reason; nothing marked."},
    },
    summary="Submit an approved draft to WhatsApp",
    description="Meta reviews it; its decision arrives as `template.status_changed`, and an "
    "approved template goes into templates.yaml with its purpose and value sources.",
)
def submit_draft(request: Request, draft_id: _DID, body: Revision | None = None) -> DraftOut:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        row = _draft_row(session, workspace_of(request), draft_id)
        revision = body.revision if body is not None else None
        source = deps.templates_source_for(row.workspace_id)
        errors = submission.submit(session, row, source, deps.clock(), revision)
        if errors:
            message = errors[0]
            if message == submission.NO_CREDENTIALS:
                raise ApiError(409, "no_credentials", message)
            if message == submission.NOT_APPROVED:
                raise ApiError(409, "not_approved", message)
            if message in (draft_store.CHANGED, draft_store.DISCARDED_ALREADY):
                raise ApiError(409, "changed", message)
            raise ApiError(422, "meta_refused", message)
        return _draft(row, _existing(request))


@router.post(
    "/template-drafts/check",
    response_model=CheckResult,
    responses={
        **_AUTH,
        409: {
            "model": ErrorBody,
            "description": "`no_credentials`; `templates_file_busy`: Meta's update isn't in "
            "templates.yaml yet (try again).",
        },
        502: {"model": ErrorBody, "description": "`fetch_failed`: WhatsApp didn't list them."},
    },
    summary="Check the submitted drafts with WhatsApp",
    description="For when Meta's webhook didn't arrive: reads the account's templates and "
    "applies each submitted draft's status, as Check with WhatsApp does.",
)
def check_drafts(request: Request) -> CheckResult:
    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    if not can_submit(deps, workspace_id):
        raise ApiError(409, "no_credentials", submission.NO_CREDENTIALS)
    source, notifier = deps.templates_source_for(workspace_id), deps.notifier_for(workspace_id)
    with deps.session_factory() as session:
        try:
            decisions = submission.check(
                session, holder_of(request), source, deps.clock(), workspace_id
            )
        except TemplatesFetchError as exc:
            raise ApiError(502, "fetch_failed", str(exc)) from None
        except submission.TemplatesFileNotSaved as exc:
            submission.tell(notifier, deps.settings.public_base_url, exc.decisions)
            raise ApiError(
                409, "templates_file_busy", f"Meta's update isn't in templates.yaml yet: {exc}"
            ) from None
    submission.tell(notifier, deps.settings.public_base_url, decisions)
    return CheckResult(
        decisions=[
            {"draft_id": d.draft_id, "name": d.name, "status": d.status, "reason": d.reason}
            for d in decisions
        ]
    )


def _claude(request: Request) -> ClaudeClient:
    """The workspace's Claude client; `ApiError` 409 when it has none or its budget is spent."""
    claude = request.app.state.deps.claude_for(workspace_of(request))
    if claude is None:
        raise ApiError(409, "no_claude", setup_page.NO_CLAUDE)
    try:
        claude.check()
    except BudgetReached as exc:
        raise budget_reached(exc) from None
    return claude


def _existing(request: Request) -> list[str]:
    return existing_names(read_folder(holder_of(request).folder))


def _draft_row(session, workspace_id: int, did: int) -> TemplateDraft:
    row = get_in_workspace(session, TemplateDraft, did, workspace_id)
    if row is None:
        raise ApiError(404, "draft_not_found", "No template draft with this id.")
    return row


def _stale(exc: draft_store.Stale) -> ApiError:
    code = "keep_identity" if str(exc) == draft_store.KEEP_IDENTITY else "changed"
    return ApiError(409, code, str(exc))


def _draft(row: TemplateDraft, existing: list[str]) -> DraftOut:
    draft = Draft.model_validate(row.draft) if row.draft is not None else None
    taken = draft_store.taken_by_others(existing, row)
    history = row.history or []
    return DraftOut(
        id=row.id,
        purpose=row.purpose,
        state=row.state,
        revision=row.revision,
        draft=draft,
        problems=list(row.problems or []),
        can_approve=draft is not None
        and row.state == draft_store.DRAFT
        and not check_draft(draft, taken),
        error=row.error,
        note=row.note,
        copy_for_meta=meta_payload(draft) if draft is not None else None,
        meta_id=row.meta_id,
        meta_status=row.meta_status,
        meta_reason=row.meta_reason,
        meta_category=row.meta_category,
        recategorised=submission.RECATEGORISED.format(
            before=draft.category, after=row.meta_category
        )
        if row.meta_category and draft is not None
        else None,
        submitted_at=row.submitted_at,
        decided_at=row.decided_at,
        cost_usd=row.cost_usd,
        versions=len(history),
        last_by=history[-1].get("by") if history else None,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )
