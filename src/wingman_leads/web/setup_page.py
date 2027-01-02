"""The Setup page (BW-68): run the setup agent, then approve or reject each change it proposes.

Run starts the agent in a background thread, as `wingman setup` does: the templates are read from
WhatsApp first when the account is configured (saved through the holder, like Refresh on the
Templates page), then the agent reads the knowledge folder and its proposal is saved. The page
learns that a run finished through the push stream (the cursor counts proposals), and polls every
5 seconds while one is going in case it ended without a proposal.

Each change is a card (direction A, decision 87): approving it saves just that change through
`review.approve`, checked with everything already live; rejecting it writes nothing. Only the latest
proposal can be decided on, and not once it is out of date. Needs the dashboard login.
"""

import logging
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from wingman_leads.assistant.claude import BUDGET_REASON, BudgetReached
from wingman_leads.core import events
from wingman_leads.core.drafting import current_choice
from wingman_leads.core.live import cursor
from wingman_leads.db.models import SetupProposal
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace
from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED
from wingman_leads.knowledge.loader import build_knowledge, read_folder
from wingman_leads.knowledge.models import KnowledgeError
from wingman_leads.knowledge.templates_refresh import refresh_holder
from wingman_leads.knowledge.workspaces import KnowledgeNotReady
from wingman_leads.setup_agent import review
from wingman_leads.setup_agent.agent import run_setup
from wingman_leads.setup_agent.drafts import COST_NOTE
from wingman_leads.setup_agent.service import fetch_offerings
from wingman_leads.setup_agent.store import save_run
from wingman_leads.web import template_drafts
from wingman_leads.web.page_workspace import DASHBOARD, KNOWLEDGE, holder_of, workspace_of

log = logging.getLogger(__name__)

router = APIRouter(dependencies=[*DASHBOARD, KNOWLEDGE])

OLDER = 10  # earlier proposals listed
NO_CLAUDE = "Claude isn't set up on this server (DRAFTER is fake), so setup can't run here."
_CONFLICTS = {review.OUT_OF_DATE, review.NOT_LATEST, CHANGED_SINCE_OPENED}


@dataclass
class RunState:
    """One setup run, for `GET /api/setup/runs/{id}` (BW-89). Kept in memory: Wingman is one
    process (decision 77), and the proposal a run made is in the database either way."""

    id: str
    started_at: datetime
    api_key_id: int | None = None
    state: str = "running"  # running, done (a proposal was kept, maybe with an error), failed
    proposal_id: int | None = None
    failure: str | None = None  # why it ended without a proposal
    finished_at: datetime | None = None


class SetupRunner:
    """A workspace's setup runs: at most one at a time, in a background thread."""

    KEEP = 20  # finished runs remembered

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.running = False
        # Why the last run ended without a proposal being saved, if it did.
        self.failure: str | None = None
        self.current: RunState | None = None
        self._runs: dict[str, RunState] = {}

    def start(
        self,
        job: Callable[[RunState], int],
        now: datetime | None = None,
        *,
        api_key_id: int | None = None,
        failed: Callable[[RunState], None] | None = None,
    ) -> RunState | None:
        """Start `job` (which keeps a proposal and returns its id) unless a run is going: then
        None. `failed` is called when it ends without a proposal."""
        with self._lock:
            if self.running:
                return None
            self.running, self.failure = True, None
            run = RunState(
                id=uuid.uuid4().hex, started_at=now or datetime.now(UTC), api_key_id=api_key_id
            )
            self.current = run
            self._runs[run.id] = run
            for old in list(self._runs)[: -self.KEEP]:
                del self._runs[old]
            self._thread = threading.Thread(target=self._run, args=(job, run, failed), daemon=True)
            self._thread.start()
            return run

    def get(self, run_id: str) -> RunState | None:
        return self._runs.get(run_id)

    def _run(self, job, run: RunState, failed) -> None:
        try:
            run.proposal_id = job(run)
            run.state = "done"
        except KnowledgeError as exc:
            self.failure = "The knowledge doesn't load: " + "; ".join(exc.errors)
        except BudgetReached:
            self.failure = f"{BUDGET_REASON}."
        except Exception:
            log.exception("setup run failed")
            self.failure = "The run failed; the server log says why."
        finally:
            run.finished_at = datetime.now(UTC)
            if run.state != "done":
                run.state, run.failure = "failed", self.failure
                if failed is not None:
                    try:
                        failed(run)
                    except Exception:
                        log.exception("setup run's failure not announced")
            self.running = False

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)


class SetupRunners:
    """A `SetupRunner` for each workspace (BW-124): one run at a time in each, whatever the others
    are doing, and a run is known only to its own workspace's."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runners: dict[int, SetupRunner] = {}

    def of(self, workspace_id: int) -> SetupRunner:
        with self._lock:
            return self._runners.setdefault(workspace_id, SetupRunner())


def _run_job(deps, api_key_id: int | None, workspace_id: int) -> Callable[[RunState], int]:
    def job(state: RunState) -> int:
        try:
            holder = deps.holders.get(workspace_id)
        except KnowledgeNotReady as exc:
            raise KnowledgeError(exc.problems) from None
        ours, source = deps.resolved_for(workspace_id), deps.templates_source_for(workspace_id)
        # In repo mode a refresh is a pull request of its own (BW-116): a run, which only
        # proposes, reads templates.yaml as it is rather than opening one each time.
        if source is not None and holder.repo is None:
            outcome = refresh_holder(holder, source)
            if not outcome.ok:
                log.warning("setup: templates not refreshed: %s", "; ".join(outcome.errors))
        files = read_folder(holder.folder)
        body, problems = fetch_offerings(files, ours)
        try:
            build_knowledge(files, body)
        except KnowledgeError as exc:
            raise KnowledgeError(problems + exc.errors) from None
        with deps.session_factory() as session:
            choice = current_choice(session, ours, workspace_id)
            # Its key and cap now: both can have changed since the run was asked for.
            claude = deps.claude_for(workspace_id)
            if claude is None:
                raise RuntimeError("Claude was switched off")
            claude.check()
            run = run_setup(claude, choice, files, body)
            row = save_run(
                session,
                run,
                now=deps.clock(),
                api_key_id=api_key_id,
                run_id=state.id,
                workspace_id=workspace_id,
            )
            return row.id

    return job


def _failed(deps, workspace_id: int) -> Callable[[RunState], None]:
    """Sends `setup.proposal_ready` for a run that ended without a proposal."""

    def told(run: RunState) -> None:
        with deps.session_factory() as session:
            events.emit_global(
                session,
                "setup.proposal_ready",
                {"run_id": run.id, "proposal_id": None, "error": run.failure, "cost_usd": None},
                deps.clock(),
                workspace_id=workspace_id,
            )
            session.commit()

    return told


def start(
    deps,
    runner: SetupRunner,
    api_key_id: int | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> RunState | None:
    """Start a run for the workspace, whose `runner` it is, from the page or the API: the same
    job, the same events. None while its last one is still going."""
    return runner.start(
        _run_job(deps, api_key_id, workspace_id),
        deps.clock(),
        api_key_id=api_key_id,
        failed=_failed(deps, workspace_id),
    )


@router.get("/setup")
def setup_page(request: Request, proposal: int | None = None) -> Response:
    return _render(request, proposal)


@router.post("/setup/run")
def start_run(request: Request) -> Response:
    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    template_drafts.claude_of(deps, workspace_id)
    start(deps, _runner(request), workspace_id=workspace_id)
    return RedirectResponse("/setup", status_code=303)


@router.get("/setup/live")
def live(request: Request, s: str = "") -> Response:
    """204 while the page's state `s` is current; otherwise tells htmx to reload the page."""
    with request.app.state.deps.session_factory() as session:
        if _state(request, session) == s:
            return Response(status_code=204)
    return Response(headers={"HX-Refresh": "true"})


@router.post("/setup/{pid}/approve")
async def approve(
    request: Request,
    pid: int,
    change: Annotated[str | None, Form()] = None,
    all: Annotated[str | None, Form()] = None,  # noqa: A002 - the form field's name
) -> Response:
    return await run_in_threadpool(_decide, request, pid, review.approve, change, all)


@router.post("/setup/{pid}/reject")
async def reject(
    request: Request,
    pid: int,
    change: Annotated[str | None, Form()] = None,
    all: Annotated[str | None, Form()] = None,  # noqa: A002 - the form field's name
) -> Response:
    return await run_in_threadpool(_decide, request, pid, review.reject, change, all)


def _decide(request: Request, pid: int, action, change: str | None, every: str | None):
    deps = request.app.state.deps
    holder = holder_of(request)
    with deps.session_factory() as session:
        row = get_in_workspace(session, SetupProposal, pid, workspace_of(request))
        if row is None:
            raise HTTPException(status_code=404)
        ids = review.open_ids(row) if every else [change] if change else []
        outcome = action(session, row, holder, ids, deps.clock())
    if outcome.ok:
        return RedirectResponse("/setup", status_code=303)
    if outcome.code == "github":
        return _render(request, pid, failed=outcome, status_code=502)
    if outcome.code in ("pending", "conflict"):
        return _render(request, pid, failed=outcome, status_code=409)
    status = 409 if set(outcome.errors) & _CONFLICTS else 422
    return _render(request, pid, failed=outcome, status_code=status)


def _runner(request: Request) -> SetupRunner:
    return request.app.state.setup_runners.of(workspace_of(request))


def _state(request: Request, session) -> str:
    """The latest proposal, whether a run is going, and how far the drafts have changed."""
    running = _runner(request).running
    now = cursor(session, workspace_of(request))
    return f"{now.setup_id}.{int(running)}.{now.drafts}"


def _render(
    request: Request,
    pid: int | None,
    *,
    failed: review.Outcome | None = None,
    status_code: int = 200,
) -> Response:
    deps = request.app.state.deps
    workspace_id, holder, runner = workspace_of(request), holder_of(request), _runner(request)
    with deps.session_factory() as session:
        newest = review.latest(session, workspace_id)
        row = newest if pid is None else get_in_workspace(session, SetupProposal, pid, workspace_id)
        if pid is not None and row is None:
            raise HTTPException(status_code=404)
        older = session.scalars(
            for_workspace(select(SetupProposal), SetupProposal, workspace_id)
            .where(SetupProposal.id != (row.id if row else 0))
            .order_by(SetupProposal.id.desc())
            .limit(OLDER)
        ).all()
        is_latest = row is not None and newest is not None and row.id == newest.id
        changes = review.changes(row) if row is not None and not row.error else []
        context = {
            "row": row,
            "is_latest": is_latest,
            "changes": changes,
            "open": [c for c in changes if c.state == review.OPEN],
            "out_of_date": is_latest and bool(changes) and review.out_of_date(row, holder),
            "older": [(p, _tally(p)) for p in older],
            "running": runner.running,
            "failure": runner.failure,
            "can_run": deps.claude_for(workspace_id) is not None,
            "state": _state(request, session),
            "failed": failed,
            "card_failed": failed.change if failed else None,
            "drafts": (drafts := template_drafts.views(session, holder, workspace_id)),
            "drafted": {d.row.purpose: d.row.id for d in drafts},
            "cost_note": COST_NOTE,
            "can_submit": template_drafts.can_submit(deps, workspace_id),
            # In repo mode, the approvals' own pull requests (BW-116).
            "setup_pulls": [
                p
                for p in (holder.drafts.changes() if holder.drafts else [])
                if p.kind in (review.TEMPLATES_KIND, review.PATH_KIND)
                and p.state in ("opening", "open")
            ],
        }
        return request.app.state.templates.TemplateResponse(
            request, "setup.html", context, status_code=status_code
        )


def _tally(row: SetupProposal) -> str:
    if row.error:
        return f"No proposal: {row.error}"
    states = [d.get("state") for d in (row.decisions or {}).values()]
    approved, rejected = states.count(review.APPROVED), states.count(review.REJECTED)
    if not approved and not rejected:
        return "Nothing decided"
    return f"{approved} approved, {rejected} rejected"
