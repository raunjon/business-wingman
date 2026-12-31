"""The draft pipeline: turn every lead whose debounce has passed into a draft.

For each due lead: claim it, read what is unanswered, draft (or hold non-text for a person),
check, route, then send automatically or queue the draft and notify the owner.

Safe to run repeatedly, from several callers and after a crash:
- A lead is claimed with one conditional update, committed before drafting, so two callers
  never draft the same lead. A claim older than `CLAIM_LEASE_SECONDS` (left by a crashed
  process) is taken over.
- `draft_due_at` is stored, so a restart still drafts a lead whose message came in before it.
- The draft is published only if nothing changed while it was being written: a new inbound
  message, or the owner dealing with the lead, makes it `superseded` instead.
- Workspaces take turns, and each lead is claimed only while its workspace is active (BW-124).
- One lead's failure is logged and its claim kept until the lease runs out, so the others go
  on and the failing lead isn't retried (and billed) on every pass.

No database lock is held while the model is called. Logs carry lead and draft ids only.
"""

import logging
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.orm import Session

from wingman_leads.assistant.claude import BUDGET_REACHED, BUDGET_REASON
from wingman_leads.assistant.drafter import Drafter
from wingman_leads.assistant.prompt import PROMPT_VERSION
from wingman_leads.assistant.schema import DraftOutcome, HistoryItem, LeadStatus
from wingman_leads.channels.base import UNKNOWN_OUTCOMES, ChannelError
from wingman_leads.checks.run import CheckFailure, run_checks
from wingman_leads.core import (
    api_keys,
    interest,
    lead_facts,
    lead_offerings,
    lead_status,
    signals,
    spend,
    stages,
    template_sends,
)
from wingman_leads.core.delivery import (
    NOT_DELIVERED,
    alert,
    apply_waiting_reports,
)
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.core.routing import Route, decide
from wingman_leads.db.base import utcnow
from wingman_leads.db.models import CategorySetting, Draft, Lead, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.db.workspaces import active, active_ids, is_active
from wingman_leads.knowledge.models import Knowledge
from wingman_leads.knowledge.workspaces import KnowledgeNotReady
from wingman_leads.notify.base import NOTIFY_TITLE, Notifier

if TYPE_CHECKING:
    from wingman_leads.web.app import AppDeps

log = logging.getLogger(__name__)

# Longer than the drafter's worst case, including its retry.
CLAIM_LEASE_SECONDS = 300
# How long a pass over several workspaces goes on starting leads; see `WorkerThread`.
PASS_SECONDS = 30.0
HISTORY_MESSAGES = 20
NON_TEXT = "non-text message"
DRAFTING_FAILED = "drafting failed"
SENDING_FAILED = "sending failed"
SENDING_UNCLEAR = "sending failed; it may have reached the lead"
AUTO_SEND_FAILED = "Wingman tried to send this reply automatically."
# Not a channel's own refusal, so it may have failed after the message left (say, while storing it).
_SEND_BROKE = (
    "Sending failed for a reason Wingman doesn't recognise, so it can't tell whether the message "
    "was sent. The details are in the server log; check with the lead before sending it again."
)


@dataclass
class _Work:
    """What was read for one claimed lead before drafting."""

    lead_id: int
    due_at: datetime
    # This pass's claim on the lead, and the time used for everything done for it.
    claimed_at: datetime
    covers_up_to_message_id: int
    history: list[HistoryItem]
    non_text: bool
    # The offering the lead is about (BW-74), told to the drafter, with the facts about it the
    # next stage needs that the lead hasn't received (BW-79), as the drafter reads them.
    offering_id: str | None = None
    missing: list[str] | None = None
    # What has happened to the lead (BW-93), and the mark of its newest payment, cancellation
    # and outcome: one arriving while the draft is written supersedes it.
    status: LeadStatus | None = None
    status_mark: tuple[int, int] = (0, 0)


class CurrentDrafter:
    """A workspace's drafter as it is at each draft, so a key, cap or model changed during a long
    pass applies to its next lead (BW-125)."""

    def __init__(self, ask: Callable[[], Drafter]):
        self._ask = ask

    def draft(self, *args, **kwargs) -> DraftOutcome:
        return self._ask().draft(*args, **kwargs)


class WorkerThread(threading.Thread):
    """Runs a pass over every active workspace each `interval` seconds until `stop()`.

    The workspaces take turns, a lead at a time (BW-124), so many due leads in one never keep
    another's waiting for the pass to end. A pass that has taken `PASS_SECONDS` starts no more
    leads, once each workspace has had one: those left are still due, and the next pass gives
    every workspace a turn again. With one workspace there is nobody to make way for, and a pass
    takes every due lead.

    What fails in a workspace ends its part of the pass and nobody else's. It is logged (error type
    and stack only, never the error's message, which could quote a lead's text or number) and the
    next pass runs as usual.
    """

    def __init__(self, deps: "AppDeps", interval: float):
        super().__init__(name="wingman-worker", daemon=True)
        self._deps = deps
        self._interval = interval
        self._stopping = threading.Event()
        # Why each workspace skipped is skipped, as last logged.
        self._skipped: dict[int, list[str]] = {}

    def run(self) -> None:
        log.info("worker started, a pass every %ss", self._interval)
        while not self._stopping.is_set():
            self.run_once(now=self._deps.clock())
            self._stopping.wait(self._interval)
        log.info("worker stopped")

    def stop(self, timeout: float = 5) -> None:
        """Ask the loop to end and wait for the pass in progress, if any, to finish."""
        self._stopping.set()
        if self.is_alive():
            self.join(timeout)
            if self.is_alive():
                log.warning("worker still busy after %ss; leaving it to exit", timeout)

    def run_once(self, now: datetime) -> list[int]:
        """One pass over the active workspaces and their leads due at `now`. Never raises."""
        deps = self._deps
        try:
            # API usage past its retention (BW-84); a failure here never stops drafting.
            with deps.session_factory() as session:
                api_keys.prune(session, now)
        except Exception as error:
            log.error("pruning API usage failed: %s", type(error).__name__)
        try:
            with deps.session_factory() as session:
                workspace_ids = active_ids(session)
        except Exception as error:
            _log_failure("worker pass failed", error)
            return []

        ends = time.monotonic() + PASS_SECONDS
        shared = len(workspace_ids) > 1

        def late() -> bool:
            return shared and time.monotonic() >= ends

        created = []
        turns = deque((id, self._workspace(id, now, late)) for id in workspace_ids)
        while turns:
            workspace_id, steps = turns.popleft()
            try:
                draft_id = next(steps)
            except StopIteration:
                continue
            except Exception as error:
                _log_failure(f"workspace {workspace_id}: worker pass failed", error)
                continue
            if draft_id is not None:
                created.append(draft_id)
            turns.append((workspace_id, steps))
        return created

    def _workspace(
        self, workspace_id: int, now: datetime, late: Callable[[], bool]
    ) -> Iterator[int | None]:
        """The workspace's part of a pass, with its own knowledge, channels and alerts, a step at
        a time (see `_steps`)."""
        deps = self._deps
        core, notifier = deps.core_for(workspace_id), deps.notifier_for(workspace_id)
        base_url = deps.settings.public_base_url
        with deps.session_factory() as session:
            k = self._knowledge(session, workspace_id)
            if k is None:
                # These need no knowledge: its messages go out through the API either way.
                _apply_waiting_reports(session, now, "", notifier, base_url, workspace_id)
                return
            yield from _steps(
                session,
                now=now,
                knowledge=k,
                drafter=CurrentDrafter(lambda: deps.drafter_for(workspace_id)),
                core=core,
                notifier=notifier,
                base_url=base_url,
                clock=deps.clock,
                late=late,
            )

    def _knowledge(self, session: Session, workspace_id: int) -> Knowledge | None:
        """The workspace's knowledge, or None when there is nothing to do with it: it isn't ready
        (said in the log once, until the reason changes), or the workspace has no leads yet."""
        if workspace_id == DEFAULT_WORKSPACE_ID:
            return self._deps.holder.current
        has_leads = session.scalar(select(for_workspace(exists(), Lead, workspace_id)))
        session.commit()
        if not has_leads:
            return None
        try:
            k = self._deps.holders.soon(workspace_id).current
        except KnowledgeNotReady as exc:
            if self._skipped.get(workspace_id) != exc.problems:
                self._skipped[workspace_id] = exc.problems
                log.warning(
                    "workspace %d: its leads are skipped, its knowledge isn't ready: %s",
                    workspace_id,
                    "; ".join(exc.problems),
                )
            return None
        if self._skipped.pop(workspace_id, None) is not None:
            log.info("workspace %d: its knowledge is ready, its leads are worked on", workspace_id)
        return k


def _log_failure(what: str, error: Exception) -> None:
    # Where, not the source lines: a line can quote what must stay out of the log.
    frames = traceback.extract_tb(error.__traceback__)
    stack = "\n".join(f"  {f.filename}:{f.lineno} in {f.name}" for f in frames)
    log.error("%s: %s\n%s", what, type(error).__name__, stack)


def process_due(
    session: Session,
    *,
    now: datetime,
    knowledge: Knowledge,
    drafter: Drafter,
    core: MessagingCore,
    notifier: Notifier,
    base_url: str,
    clock: Callable[[], datetime] = utcnow,
) -> list[int]:
    """Draft every lead of the core's workspace due at `now`, oldest first. Returns the ids
    of drafts that were sent automatically or queued for the owner (not those discarded as
    superseded).

    `now` picks the due leads. Each lead is then claimed, drafted and published at its own
    claim time (`clock()`, never earlier than `now`), so a long pass can't leave a lead with a
    claim that has already expired.
    """
    steps = _steps(
        session,
        now=now,
        knowledge=knowledge,
        drafter=drafter,
        core=core,
        notifier=notifier,
        base_url=base_url,
        clock=clock,
    )
    return [draft_id for draft_id in steps if draft_id is not None]


def _steps(
    session: Session,
    *,
    now: datetime,
    knowledge: Knowledge,
    drafter: Drafter,
    core: MessagingCore,
    notifier: Notifier,
    base_url: str,
    clock: Callable[[], datetime],
    late: Callable[[], bool] = lambda: False,
) -> Iterator[int | None]:
    """`process_due` a step at a time, so workspaces can take turns: it stops after each lead
    (giving its draft's id, or None) and each template sent, with nothing open in the database.
    Once `late()`, no more leads are started after the first."""
    workspace_id = core.workspace_id
    _apply_waiting_reports(session, now, knowledge.version, notifier, base_url, workspace_id)
    _rescore_interest(session, now, knowledge, workspace_id)

    due_ids = session.scalars(
        for_workspace(select(Lead.id), Lead, workspace_id)
        .where(Lead.draft_due_at <= now)
        .order_by(Lead.draft_due_at, Lead.id)
    ).all()
    session.commit()

    for lead_id in due_ids:
        draft_id = None
        try:
            claimed_at = max(now, clock())
            due_at = _claim(session, lead_id, now, claimed_at, workspace_id)
            if due_at is None:
                continue
            draft_id = _process_lead(
                session,
                lead_id,
                due_at,
                claimed_at,
                clock,
                knowledge,
                drafter,
                core,
                notifier,
                base_url,
            )
        except Exception:
            session.rollback()
            log.exception("processing lead %d failed; retried after the claim lease", lead_id)
        yield draft_id
        if late():
            break
    # After drafting, so signals just recorded move their leads in this same pass.
    _advance_stages(session, now, knowledge, workspace_id)
    yield from _send_templates(session, core, now, knowledge, late)


def _advance_stages(session: Session, now: datetime, k: Knowledge, workspace_id: int) -> None:
    """Leads something happened to, moved along the path (BW-78)."""
    try:
        stages.update_due(session, k, now, workspace_id)
        session.commit()
    except Exception:
        session.rollback()
        log.exception("moving leads along the path failed; retried next pass")


def _send_templates(
    session: Session,
    core: MessagingCore,
    now: datetime,
    k: Knowledge,
    late: Callable[[], bool],
) -> Iterator[None]:
    """Templates proposed by stages switched to automatic, sent (BW-81), one a step. Once
    `late()`, those left after the first wait for the next pass."""
    try:
        for _ in template_sends.send_each(session, core, k, now):
            yield
            if late():
                break
    except Exception:
        session.rollback()
        log.exception("sending automatic templates failed; retried next pass")


def _rescore_interest(session: Session, now: datetime, k: Knowledge, workspace_id: int) -> None:
    """Leads whose interest is missing, from rules since edited, or an hour old (BW-76)."""
    try:
        interest.rescore_due(session, k.interest_rules, now, workspace_id)
        session.commit()
    except Exception:
        session.rollback()
        log.exception("re-scoring interest failed; retried next pass")


def _apply_waiting_reports(
    session: Session,
    now: datetime,
    knowledge_version: str,
    notifier: Notifier,
    base_url: str,
    workspace_id: int,
) -> None:
    """Delivery reports that arrived before their message was stored; see `core.delivery`."""
    try:
        failures = apply_waiting_reports(
            session, now=now, knowledge_version=knowledge_version, workspace_id=workspace_id
        )
        session.commit()
    except Exception:
        session.rollback()
        log.exception("applying waiting delivery reports failed; retried next pass")
        return
    alert(notifier, base_url, failures)


def _process_lead(
    session: Session,
    lead_id: int,
    due_at: datetime,
    now: datetime,
    clock: Callable[[], datetime],
    k: Knowledge,
    drafter: Drafter,
    core: MessagingCore,
    notifier: Notifier,
    base_url: str,
) -> int | None:
    """Draft for a lead claimed at `now`; the id of a draft sent or queued."""
    work = _read(session, lead_id, due_at, now, k, core.workspace_id)
    if work is None:
        _finish(_fresh_lead(session, lead_id, core.workspace_id, lock=True), due_at, now)
        session.commit()
        return None

    if work.non_text:
        outcome = None
    else:
        outcome = _draft(drafter, k, work.history, now, work.offering_id, work.missing, work.status)

    # Drafting takes time: the window and the send are judged when the draft is published.
    published_at = max(now, clock())
    draft, route = _publish(session, work, outcome, published_at, k, core)
    if draft.status == "pending":
        _notify(notifier, draft, route, base_url)
    return None if draft.status == "superseded" else draft.id


def _claim(
    session: Session, lead_id: int, pass_now: datetime, now: datetime, workspace_id: int
) -> datetime | None:
    """Claim the lead at `now` and return its due time, or None if someone else holds it, or its
    workspace was suspended since the pass picked it (BW-124)."""
    lease_start = now - timedelta(seconds=CLAIM_LEASE_SECONDS)
    claimed = session.execute(
        for_workspace(update(Lead), Lead, workspace_id)
        .where(
            Lead.id == lead_id,
            Lead.draft_due_at <= pass_now,
            or_(Lead.draft_claimed_at.is_(None), Lead.draft_claimed_at <= lease_start),
            is_active(workspace_id),
        )
        .values(draft_claimed_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        session.rollback()
        return None
    due_at = session.scalar(
        for_workspace(select(Lead.draft_due_at), Lead, workspace_id).where(Lead.id == lead_id)
    )
    session.commit()
    return due_at


def _read(
    session: Session,
    lead_id: int,
    due_at: datetime,
    claimed_at: datetime,
    k: Knowledge,
    workspace_id: int,
) -> _Work | None:
    """The unanswered inbound messages and recent history, or None if there is nothing to draft
    now: nothing unanswered, or a message since the claim has postponed the due time."""
    lead = _fresh_lead(session, lead_id, workspace_id)
    # Only inbound ids count: an outbound reply sent late must never hide a newer inbound.
    unanswered = for_workspace(select(Message), Message, workspace_id).where(
        Message.lead_id == lead_id, Message.direction == "in"
    )
    if lead.resolved_up_to_message_id is not None:
        unanswered = unanswered.where(Message.id > lead.resolved_up_to_message_id)
    pending = session.scalars(unanswered.order_by(Message.id)).all()
    if not pending:
        return None

    recent = session.scalars(
        for_workspace(select(Message), Message, workspace_id)
        .where(Message.lead_id == lead_id)
        .order_by(Message.id.desc())
        .limit(HISTORY_MESSAGES)
    ).all()
    history = [
        HistoryItem(direction=m.direction, text=m.body, kind=m.kind, at=m.created_at)
        for m in reversed(recent)
    ]
    # Read last, after the messages: a message committed since the claim moved draft_due_at
    # with it, so its debounce isn't skipped. The caller releases the lead, keeping that time.
    if _fresh_lead(session, lead_id, workspace_id).draft_due_at != due_at:
        session.commit()
        return None
    # The mark before the status, and the lead (its stage, stage_due) read again after it: a
    # payment or outcome committed in between then shows as a changed mark when the draft is
    # published, never as a status that lacks it.
    status_mark = lead_status.mark(session, lead_id, workspace_id)
    lead = _fresh_lead(session, lead_id, workspace_id)
    link = lead_offerings.current(session, lead_id, k, workspace_id)
    facts = lead_facts.for_lead(session, lead, link.offering if link else None, k)
    status = lead_status.for_lead(session, lead, k)
    work = _Work(
        lead_id=lead_id,
        due_at=due_at,
        claimed_at=claimed_at,
        covers_up_to_message_id=pending[-1].id,
        history=history,
        non_text=any(m.kind == "other" for m in pending),
        offering_id=link.offering_id if link else None,
        missing=lead_facts.labels(facts.missing) if facts and facts.missing else None,
        status=None if status.empty() else status,
        status_mark=status_mark,
    )
    session.commit()  # hold nothing open while the model is called
    return work


def _draft(
    drafter: Drafter,
    k: Knowledge,
    history: list[HistoryItem],
    now: datetime,
    offering_id: str | None = None,
    missing: list[str] | None = None,
    status: LeadStatus | None = None,
) -> DraftOutcome:
    try:
        # Told only when there is something to tell, so a drafter written before BW-79 (or
        # BW-93) still works.
        if status is not None:
            return drafter.draft(k, history, now, offering_id, missing, status=status)
        if missing:
            return drafter.draft(k, history, now, offering_id, missing)
        return drafter.draft(k, history, now, offering_id)
    except Exception as error:
        # The drafter promises not to raise; if it does, a person still gets the lead.
        log.exception("drafter raised")
        return DraftOutcome(
            result=None,
            error=f"drafter_crashed: {type(error).__name__}",
            model="unknown",
            prompt_version=PROMPT_VERSION,
        )


def _publish(
    session: Session,
    work: _Work,
    outcome: DraftOutcome | None,
    now: datetime,
    k: Knowledge,
    core: MessagingCore,
) -> tuple[Draft, Route | None]:
    """Store the draft and send it or queue it, unless what it answers changed meanwhile."""
    failures: list[CheckFailure] = []
    if outcome is not None and outcome.result is not None:
        failures = run_checks(outcome.result, k, now)

    # Locked before anything is read, so the checks below see what is committed now.
    lead = _fresh_lead(session, work.lead_id, core.workspace_id, lock=True)
    draft = _new_draft(work, outcome, failures, k, now, core.workspace_id)
    session.add(draft)
    # Spent whatever happens to the draft next (BW-85).
    spend.for_draft(session, draft, outcome, now)

    latest_inbound = session.scalar(
        for_workspace(select(func.max(Message.id)), Message, lead.workspace_id).where(
            Message.lead_id == lead.id, Message.direction == "in"
        )
    )
    resolved = lead.resolved_up_to_message_id
    covers = work.covers_up_to_message_id
    lost_claim = lead.draft_claimed_at != work.claimed_at
    new_inbound = latest_inbound > covers
    owner_dealt = resolved is not None and resolved >= covers
    # The owner moved the lead to another offering while this was being written (BW-74).
    link = lead_offerings.current(session, lead.id, k, lead.workspace_id)
    moved = (link.offering_id if link else None) != work.offering_id
    # A payment, cancellation or call outcome arrived meanwhile (BW-93): the draft may be wrong.
    moved = moved or lead_status.mark(session, lead.id, lead.workspace_id) != work.status_mark
    # The workspace was suspended meanwhile (BW-124): nothing goes out, and the lead stays due for
    # when it is resumed.
    moved = moved or not active(session, lead.workspace_id)
    if not lost_claim and outcome is not None and outcome.result is not None:
        # What the lead said stays true even if this draft is never sent.
        session.flush()
        signals.record(
            session,
            lead.id,
            covers,
            outcome.result.signals,
            draft.id,
            now,
            k.signals,
            lead.workspace_id,
        )
        lead_offerings.from_model(
            session, lead.id, outcome.result.offering, k, now, lead.workspace_id
        )
    if not lost_claim:
        # The lead wrote, so its interest may have changed even when drafting failed (BW-76).
        interest.rescore(session, lead, k.interest_rules, now)
    if lost_claim or new_inbound or owner_dealt or moved:
        # Kept for its token cost, but never sent or queued.
        draft.status = "superseded"
        draft.decided_at = now
        # If the claim was lost, drafting outlived the lease and another caller took the lead
        # over: its claim and due time are theirs now, so they are left alone.
        if lost_claim:
            log.warning("lead %d was taken over during drafting", lead.id)
        elif new_inbound or (moved and not owner_dealt):
            # A message came in, or the lead moved to another offering or had a payment,
            # cancellation or outcome, or its workspace was suspended, while this was written.
            # Keep the lead due (a retried older message doesn't move draft_due_at), so the next
            # pass answers it all.
            _finish(lead, work.due_at, now, keep_due=True)
        else:
            # The owner dealt with these messages meanwhile; nothing further is due.
            _finish(lead, work.due_at, now)
        session.commit()
        log.info("draft %d for lead %d superseded during drafting", draft.id, lead.id)
        return draft, None

    held = _held_failures(session, lead, covers)

    route = None
    if outcome is not None and outcome.result is not None:
        modes = {
            category_id: mode
            for category_id, mode in session.execute(
                for_workspace(
                    select(CategorySetting.category_id, CategorySetting.mode),
                    CategorySetting,
                    lead.workspace_id,
                )
            )
        }
        route = decide(outcome.result, failures, modes, k, window_open=core.window_open(lead, now))

    if route is not None and route.auto:
        session.flush()
        try:
            with session.begin_nested():
                core.send_text(
                    session,
                    lead_id=lead.id,
                    text=draft.reply,
                    sender="assistant",
                    now=now,
                    draft_id=draft.id,
                    buttons=draft.buttons or (),
                )
        except Exception as error:
            log.exception("automatic send failed for draft %d; queued for the owner", draft.id)
            unknown = isinstance(error, ChannelError) and error.reason in UNKNOWN_OUTCOMES
            route = Route(auto=False, reasons=[SENDING_UNCLEAR if unknown else SENDING_FAILED])
            # Saved so the lead page says it, above all that the reply may have arrived anyway.
            detail = str(error) if isinstance(error, ChannelError) else _SEND_BROKE
            draft.send_error = f"{AUTO_SEND_FAILED} {detail}"
        else:
            draft.status = "auto_sent"
            draft.decided_at = now
            draft.decided_by = "auto"
            lead.resolved_up_to_message_id = covers
    if draft.status != "auto_sent":
        draft.status = "pending"
    # A held "reply not delivered" draft for messages this draft answers is replaced by it, so
    # the lead stays one pending draft. Its warning moves over unless this draft went out.
    for old in held:
        old.status = "superseded"
        old.decided_at = now
        if draft.status == "pending" and draft.send_error is None:
            draft.send_error = old.send_error

    _finish(lead, work.due_at, now)
    session.commit()
    log.info("draft %d for lead %d: %s", draft.id, lead.id, draft.status)
    return draft, route


def _held_failures(session: Session, lead: Lead, covers: int) -> list[Draft]:
    """Pending drafts held only because a reply wasn't delivered, for messages up to `covers`.
    Read under the lead's lock, which `needs_answer_again` takes too."""
    return list(
        session.scalars(
            for_workspace(select(Draft), Draft, lead.workspace_id).where(
                Draft.lead_id == lead.id,
                Draft.status == "pending",
                Draft.needs_human_reason == NOT_DELIVERED,
                Draft.covers_up_to_message_id <= covers,
            )
        )
    )


def _new_draft(
    work: _Work,
    outcome: DraftOutcome | None,
    failures: list[CheckFailure],
    k: Knowledge,
    now: datetime,
    workspace_id: int,
) -> Draft:
    draft = Draft(
        workspace_id=workspace_id,
        lead_id=work.lead_id,
        reply="",
        knowledge_version=k.version,
        covers_up_to_message_id=work.covers_up_to_message_id,
        check_failures=[f.to_dict() for f in failures],
        created_at=now,
    )
    if outcome is None:
        draft.model = "none"
        draft.prompt_version = PROMPT_VERSION
        draft.needs_human = True
        draft.needs_human_reason = NON_TEXT
        return draft

    draft.model = outcome.model
    draft.prompt_version = outcome.prompt_version
    draft.input_tokens = outcome.input_tokens
    draft.output_tokens = outcome.output_tokens
    draft.cache_read_tokens = outcome.cache_read_tokens
    draft.cache_write_tokens = outcome.cache_write_tokens
    result = outcome.result
    if result is None:
        draft.needs_human = True
        draft.needs_human_reason = (
            BUDGET_REASON if outcome.error == BUDGET_REACHED else DRAFTING_FAILED
        )
        draft.error = outcome.error or "no result"
        return draft

    draft.categories = list(result.categories)
    draft.reply = result.reply
    draft.citations = list(result.citations)
    draft.buttons = faq_buttons(result.citations, k)
    draft.needs_human = result.needs_human
    draft.needs_human_reason = result.needs_human_reason
    return draft


def faq_buttons(citations: list[str], k: Knowledge) -> list[str] | None:
    """The tap buttons of the first cited FAQ that has any (BW-94), or None. Taken from the
    knowledge the draft was written against, never from the model."""
    faqs = {f"faq:{faq.id}": faq for faq in k.faqs}
    for citation in citations:
        faq = faqs.get(citation)
        if faq is not None and faq.buttons:
            return list(faq.buttons)
    return None


def _finish(lead: Lead, due_at: datetime, now: datetime, keep_due: bool = False) -> None:
    """Release the claim on a lead read under lock. Clear the due time only if no message has
    moved it since the claim: a message that arrived during drafting set a new one, which must
    survive. With `keep_due`, the lead stays due (at the latest `now`) for the next pass."""
    if keep_due:
        if lead.draft_due_at is None:
            lead.draft_due_at = now
    elif lead.draft_due_at == due_at:
        lead.draft_due_at = None
    lead.draft_claimed_at = None


def _notify(notifier: Notifier, draft: Draft, route: Route | None, base_url: str) -> None:
    """Tell the owner. Only fixed phrases, known category ids and check codes: no message
    text, draft text or phone numbers. A failure here never undoes the stored draft."""
    if draft.error is not None:
        body = DRAFTING_FAILED
    elif draft.needs_human_reason == NON_TEXT and route is None:
        body = NON_TEXT
    elif route is not None and route.reasons:
        body = "; ".join(route.reasons)
    else:
        body = "a draft is waiting for approval"
    try:
        notifier.notify(NOTIFY_TITLE, body, f"{base_url.rstrip('/')}/leads/{draft.lead_id}")
    except Exception:
        log.exception("notifying the owner about draft %d failed", draft.id)


def _fresh_lead(session: Session, lead_id: int, workspace_id: int, lock: bool = False) -> Lead:
    """The lead as stored now. With `lock`, the write lock is taken *before* it is read and held
    until commit, so nobody can change it between this read and what is written after it."""
    if lock:
        # A no-op write: a row lock on Postgres, and the database write lock on SQLite, which
        # ignores FOR UPDATE and would otherwise only lock at the first flush, after the read.
        session.execute(
            for_workspace(update(Lead), Lead, workspace_id)
            .where(Lead.id == lead_id)
            .values(draft_claimed_at=Lead.draft_claimed_at)
            .execution_options(synchronize_session=False)
        )
    query = (
        for_workspace(select(Lead), Lead, workspace_id)
        .where(Lead.id == lead_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update()
    return session.scalars(query).one()
