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

from wingman_leads.db.models import TemplateDraft
from wingman_leads.setup_agent.drafter import DraftRun
from wingman_leads.setup_agent.drafts import Draft, check_draft

DRAFT, APPROVED, DISCARDED = "draft", "approved", "discarded"
HAS_PROBLEMS = "Fix the problems listed on the draft before approving it."
DISCARDED_ALREADY = "This draft was thrown away."


def current(session: Session) -> list[TemplateDraft]:
    """The drafts still in play (not discarded), newest first."""
    return list(
        session.scalars(
            select(TemplateDraft)
            .where(TemplateDraft.state != DISCARDED)
            .order_by(TemplateDraft.id.desc())
        )
    )


def start(session: Session, run: DraftRun, now: datetime) -> TemplateDraft:
    row = TemplateDraft(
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
    _agent_version(row, run, None, now)
    session.commit()
    return row


def regenerated(
    session: Session, row: TemplateDraft, run: DraftRun, note: str | None, now: datetime
) -> None:
    row.note = note or None
    row.state = DRAFT
    _agent_version(row, run, row.note, now)
    session.commit()


def edited(
    session: Session, row: TemplateDraft, draft: Draft, existing: list[str], now: datetime
) -> list[str]:
    """Save the owner's version; its problems against Meta's rules (it is saved either way)."""
    problems = check_draft(draft, existing)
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


def approve(session: Session, row: TemplateDraft, existing: list[str], now: datetime) -> list[str]:
    """Mark it ready to submit, if it passes Meta's rules now; otherwise the reasons."""
    if row.state == DISCARDED:
        return [DISCARDED_ALREADY]
    if row.draft is None:
        return [HAS_PROBLEMS]
    problems = check_draft(Draft.model_validate(row.draft), existing)
    if problems:
        row.problems = problems
        session.commit()
        return [HAS_PROBLEMS]
    row.state = APPROVED
    _changed(row, now)
    session.commit()
    return []


def discard(session: Session, row: TemplateDraft, now: datetime) -> None:
    row.state = DISCARDED
    _changed(row, now)
    session.commit()


def _agent_version(row: TemplateDraft, run: DraftRun, note: str | None, now: datetime) -> None:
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
