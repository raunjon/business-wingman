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
from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from wingman_leads.core.drafting import current_choice
from wingman_leads.core.live import cursor
from wingman_leads.db.models import SetupProposal
from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED
from wingman_leads.knowledge.loader import build_knowledge, read_folder
from wingman_leads.knowledge.models import KnowledgeError
from wingman_leads.knowledge.templates_refresh import refresh_holder
from wingman_leads.setup_agent import review
from wingman_leads.setup_agent.agent import run_setup
from wingman_leads.setup_agent.drafts import COST_NOTE
from wingman_leads.setup_agent.service import fetch_offerings
from wingman_leads.setup_agent.store import save_run
from wingman_leads.web import template_drafts
from wingman_leads.web.auth import require_login

log = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_login)])

OLDER = 10  # earlier proposals listed
NO_CLAUDE = "Claude isn't set up on this server (DRAFTER is fake), so setup can't run here."
_CONFLICTS = {review.OUT_OF_DATE, review.NOT_LATEST, CHANGED_SINCE_OPENED}


class SetupRunner:
    """At most one setup run at a time, in a background thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.running = False
        # Why the last run ended without a proposal being saved, if it did.
        self.failure: str | None = None

    def start(self, job: Callable[[], None]) -> bool:
        with self._lock:
            if self.running:
                return False
            self.running, self.failure = True, None
            self._thread = threading.Thread(target=self._run, args=(job,), daemon=True)
            self._thread.start()
            return True

    def _run(self, job: Callable[[], None]) -> None:
        try:
            job()
        except KnowledgeError as exc:
            self.failure = "The knowledge doesn't load: " + "; ".join(exc.errors)
        except Exception:
            log.exception("setup run failed")
            self.failure = "The run failed; the server log says why."
        finally:
            self.running = False

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)


def _run_job(deps) -> Callable[[], None]:
    def job() -> None:
        if deps.templates_source is not None:
            outcome = refresh_holder(deps.holder, deps.templates_source)
            if not outcome.ok:
                log.warning("setup: templates not refreshed: %s", "; ".join(outcome.errors))
        files = read_folder(deps.holder.folder)
        body, problems = fetch_offerings(files, deps.settings)
        try:
            build_knowledge(files, body)
        except KnowledgeError as exc:
            raise KnowledgeError(problems + exc.errors) from None
        with deps.session_factory() as session:
            choice = current_choice(session, deps.settings)
            run = run_setup(deps.claude, choice, files, body)
            save_run(session, run, now=deps.clock())

    return job


@router.get("/setup")
def setup_page(request: Request, proposal: int | None = None) -> Response:
    return _render(request, proposal)


@router.post("/setup/run")
def start_run(request: Request) -> Response:
    deps = request.app.state.deps
    if deps.claude is None:
        raise HTTPException(status_code=409, detail=NO_CLAUDE)
    request.app.state.setup_runner.start(_run_job(deps))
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
    with deps.session_factory() as session:
        row = session.get(SetupProposal, pid)
        if row is None:
            raise HTTPException(status_code=404)
        ids = review.open_ids(row) if every else [change] if change else []
        outcome = action(session, row, deps.holder, ids, deps.clock())
    if outcome.ok:
        return RedirectResponse("/setup", status_code=303)
    status = 409 if set(outcome.errors) & _CONFLICTS else 422
    return _render(request, pid, failed=outcome, status_code=status)


def _state(request: Request, session) -> str:
    """The latest proposal, whether a run is going, and how far the drafts have changed."""
    running = request.app.state.setup_runner.running
    now = cursor(session)
    return f"{now.setup_id}.{int(running)}.{now.drafts}"


def _render(
    request: Request,
    pid: int | None,
    *,
    failed: review.Outcome | None = None,
    status_code: int = 200,
) -> Response:
    deps = request.app.state.deps
    runner: SetupRunner = request.app.state.setup_runner
    with deps.session_factory() as session:
        newest = review.latest(session)
        row = newest if pid is None else session.get(SetupProposal, pid)
        if pid is not None and row is None:
            raise HTTPException(status_code=404)
        older = session.scalars(
            select(SetupProposal)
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
            "out_of_date": is_latest and bool(changes) and review.out_of_date(row, deps.holder),
            "older": [(p, _tally(p)) for p in older],
            "running": runner.running,
            "failure": runner.failure,
            "can_run": deps.claude is not None,
            "state": _state(request, session),
            "failed": failed,
            "card_failed": failed.change if failed else None,
            "drafts": (drafts := template_drafts.views(session, deps.holder)),
            "drafted": {d.row.purpose: d.row.id for d in drafts},
            "cost_note": COST_NOTE,
            "can_submit": template_drafts.can_submit(deps),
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
