"""Template drafts in the database (BW-69): each version kept, the agent's and the owner's.

A draft is made for a gap (`start`), replaced by a new agent version when the owner regenerates it
with a note (`regenerated`), or by the owner's own version when they edit it (`edited`). Every
version goes into `history` with who made it, its problems and the note. `approve` marks a draft
that passes Meta's rules ready to submit; `discard` throws it away. Approved or discarded drafts
are not changed again, except that an edit or regeneration of an approved one makes it a draft
again.
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.core import spend
from wingman_leads.db.models import TemplateDraft
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.db.workspaces import WorkspaceLocks
from wingman_leads.setup_agent.drafter import DraftRun
from wingman_leads.setup_agent.drafts import Draft, check_draft

DRAFT, APPROVED, DISCARDED = "draft", "approved", "discarded"
# Sent to Meta (BW-70); `meta_status` says where its review is.
SUBMITTED = "submitted"
# Meta's statuses on which the owner can change a submitted template and send it again.
CAN_RESUBMIT = {"rejected", "paused"}
KEEP_IDENTITY = (
    "A template sent to WhatsApp keeps its name and language: Meta reviews it again under the "
    "same ones. Change the rest, or draft a new template."
)
WITH_META = (
    "This template is with WhatsApp ({status}). It can be changed again if Meta rejects or "
    "pauses it."
)
HAS_PROBLEMS = "Fix the problems listed on the draft before approving it."
DISCARDED_ALREADY = "This draft was thrown away."
CHANGED = (
    "This draft changed since you opened it (in another tab, or by a regeneration). "
    "Look at it again and redo your change."
)
# Changes are made one at a time, each on a fresh copy of the row checked against the revision
# the owner saw, so a slow regeneration or an old tab can't overwrite what happened meanwhile.
# One lock a workspace: a submission holds it while Meta answers.
CHANGING = WorkspaceLocks()


class Stale(Exception):
    """The draft is not as the owner (or the regeneration) last saw it."""


def _check(session: Session, row: TemplateDraft, revision: int | None) -> None:
    session.refresh(row)
    if row.state == DISCARDED:
        raise Stale(DISCARDED_ALREADY)
    if revision is not None and row.revision != revision:
        raise Stale(CHANGED)


def _editable(row: TemplateDraft) -> None:
    if row.state == SUBMITTED and row.meta_status not in CAN_RESUBMIT:
        raise Stale(WITH_META.format(status=row.meta_status or "in review"))


def current(session: Session, workspace_id: int = DEFAULT_WORKSPACE_ID) -> list[TemplateDraft]:
    """The workspace's drafts still in play (not discarded), newest first."""
    return list(
        session.scalars(
            for_workspace(select(TemplateDraft), TemplateDraft, workspace_id)
            .where(TemplateDraft.state != DISCARDED)
            .order_by(TemplateDraft.id.desc())
        )
    )


def start(
    session: Session,
    run: DraftRun,
    now: datetime,
    api_key_id: int | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> TemplateDraft:
    row = TemplateDraft(
        workspace_id=workspace_id,
        created_at=now,
        updated_at=now,
        purpose=run.purpose,
        state=DRAFT,
        history=[],
        problems=[],
        model=run.model,
        cost_usd=0.0,
        revision=1,
    )
    session.add(row)
    session.flush()
    spend.record_run(
        session,
        run,
        kind="template_draft",
        at=now,
        api_key_id=api_key_id,
        ref_id=row.id,
        workspace_id=row.workspace_id,
    )
    _agent_version(row, run, None, now)
    session.commit()
    return row


def regenerated(
    session: Session,
    row: TemplateDraft,
    run: DraftRun,
    note: str | None,
    now: datetime,
    revision: int | None = None,
    api_key_id: int | None = None,
) -> None:
    """Keep a new agent version; raises `Stale` if the draft changed since `revision`. Its
    spend counts against `api_key_id` (None: Wingman itself)."""
    # The call is made and paid for whether or not its version can still be kept.
    spend.record_run(
        session,
        run,
        kind="template_draft",
        at=now,
        api_key_id=api_key_id,
        ref_id=row.id,
        workspace_id=row.workspace_id,
    )
    session.commit()
    with CHANGING(row.workspace_id):
        _check(session, row, revision)
        _editable(row)
        _regenerated(session, row, run, note, now)


def _regenerated(
    session: Session, row: TemplateDraft, run: DraftRun, note: str | None, now: datetime
) -> None:
    row.note = note or None
    row.state = DRAFT
    _agent_version(row, run, row.note, now)
    session.commit()


def edited(
    session: Session,
    row: TemplateDraft,
    draft: Draft,
    existing: list[str],
    now: datetime,
    revision: int | None = None,
) -> list[str]:
    """Save the owner's version; its problems against Meta's rules (it is saved either way).
    Raises `Stale` if the draft changed since `revision`."""
    with CHANGING(row.workspace_id):
        _check(session, row, revision)
        _editable(row)
        return _edited(session, row, draft, existing, now)


def _edited(
    session: Session, row: TemplateDraft, draft: Draft, existing: list[str], now: datetime
) -> list[str]:
    if row.meta_id and row.draft and (draft.name, draft.language) != identity(row):
        raise Stale(KEEP_IDENTITY)
    problems = check_draft(draft, taken_by_others(existing, row))
    data = draft.model_dump()
    row.history = [
        *row.history,
        {"by": "owner", "at": now.isoformat(), "draft": data, "problems": problems},
    ]
    row.draft, row.problems, row.error = data, problems, None
    row.state = DRAFT
    _changed(row, now)
    session.commit()
    return problems


def approve(
    session: Session,
    row: TemplateDraft,
    existing: list[str],
    now: datetime,
    revision: int | None = None,
) -> list[str]:
    """Mark it ready to submit, if it is the version the owner saw and passes Meta's rules now;
    otherwise the reasons."""
    with CHANGING(row.workspace_id):
        try:
            _check(session, row, revision)
        except Stale as exc:
            return [str(exc)]
        return _approve(session, row, existing, now)


def _approve(session: Session, row: TemplateDraft, existing: list[str], now: datetime) -> list[str]:
    if row.draft is None:
        return [HAS_PROBLEMS]
    problems = check_draft(Draft.model_validate(row.draft), taken_by_others(existing, row))
    if problems:
        row.problems = problems
        session.commit()
        return [HAS_PROBLEMS]
    row.state = APPROVED
    _changed(row, now)
    session.commit()
    return []


def discard(session: Session, row: TemplateDraft, now: datetime) -> None:
    with CHANGING(row.workspace_id):
        session.refresh(row)
        row.state = DISCARDED
        _changed(row, now)
        session.commit()


def identity(row: TemplateDraft) -> tuple[str | None, str | None]:
    d = row.draft or {}
    return d.get("name"), d.get("language")


def taken_by_others(existing: list[str], row: TemplateDraft) -> list[str]:
    """The template names a draft can't use: all of them, except its own once it is on
    WhatsApp (an approved-then-paused template is in templates.yaml under its own name)."""
    own = identity(row)[0] if row.meta_id else None
    return [n for n in existing if n != own]


def _agent_version(row: TemplateDraft, run: DraftRun, note: str | None, now: datetime) -> None:
    if row.meta_id and row.draft and run.draft is not None:
        # Meta reviews a resubmitted template under the name and language it already has.
        name, language = identity(row)
        run.draft = {**run.draft, "name": name, "language": language}
    entry = {
        "by": "agent",
        "at": now.isoformat(),
        "draft": run.draft,
        "problems": run.problems,
        "note": note,
        "model": run.model,
        "cost_usd": run.cost_usd,
        "error": run.error,
    }
    row.history = [*(row.history or []), entry]
    row.model = run.model
    if row.cost_usd is not None and run.cost_usd is not None:
        row.cost_usd = row.cost_usd + run.cost_usd
    else:
        row.cost_usd = None
    row.error = run.error
    if run.draft is not None:
        row.draft, row.problems = run.draft, run.problems
    _changed(row, now)


def _changed(row: TemplateDraft, now: datetime) -> None:
    row.updated_at = now
    row.revision = (row.revision or 0) + 1
