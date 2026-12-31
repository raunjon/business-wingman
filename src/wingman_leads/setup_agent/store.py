"""Setup proposals in the database, and how the CLI prints one."""

from datetime import datetime

from sqlalchemy.orm import Session

from wingman_leads.core import events, spend
from wingman_leads.db.models import SetupProposal
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID
from wingman_leads.setup_agent.agent import SetupRun

_GAP_WORDS = {"missing": "missing", "not_approved": "not approved on WhatsApp"}


def save_run(
    session: Session,
    run: SetupRun,
    *,
    now: datetime,
    api_key_id: int | None = None,
    run_id: str | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> SetupProposal:
    """Keep the run's proposal in the workspace, and its spend against `api_key_id` (None: Wingman
    itself), and send `setup.proposal_ready` with it (`run_id`: the run that made it, from the
    page or API)."""
    row = SetupProposal(
        workspace_id=workspace_id,
        created_at=now,
        model=run.model,
        effort=run.effort,
        prompt_version=run.prompt_version,
        summary=run.summary,
        files=run.files,
        diffs=run.diffs,
        reasons=run.reasons,
        gaps=run.gaps,
        problems=run.problems,
        attempts=run.attempts,
        error=run.error,
        input_tokens=run.input_tokens,
        output_tokens=run.output_tokens,
        cache_read_tokens=run.cache_read_tokens,
        cache_write_tokens=run.cache_write_tokens,
        cost_usd=run.cost_usd,
    )
    session.add(row)
    session.flush()
    spend.record_run(
        session,
        run,
        kind="setup",
        at=now,
        api_key_id=api_key_id,
        ref_id=row.id,
        workspace_id=workspace_id,
    )
    events.emit_global(
        session,
        "setup.proposal_ready",
        {"run_id": run_id, "proposal_id": row.id, "error": row.error, "cost_usd": row.cost_usd},
        now,
        workspace_id=workspace_id,
    )
    session.commit()
    return row


def describe(row: SetupProposal) -> list[str]:
    """The proposal as the CLI prints it: summary, reasons, gaps, problems, then the diffs."""
    cost = f"${row.cost_usd:.4f}" if row.cost_usd is not None else "cost unknown"
    lines = [f"Proposal {row.id} ({row.model}, {row.effort} effort, {row.prompt_version}, {cost})"]
    if row.error:
        lines.append(f"No proposal: {row.error}")
        return lines
    if row.summary:
        lines += ["", row.summary]
    if row.reasons:
        lines += ["", "Why:"] + [f"- {r['what']}: {r['reason']}" for r in row.reasons]
    if row.gaps:
        lines += ["", "Missing templates:"]
        for gap in row.gaps:
            which = f" ({', '.join(gap['templates'])})" if gap["templates"] else ""
            lines.append(f"- {gap['purpose']}: {_GAP_WORDS.get(gap['state'], gap['state'])}{which}")
    if row.problems:
        lines += ["", "wingman check would still find these problems:"]
        lines += [f"- {p}" for p in row.problems]
    if row.diffs:
        lines.append("")
        for diff in row.diffs.values():
            lines += diff.rstrip("\n").splitlines()
    else:
        lines += ["", "No changes to the files."]
    return lines
