"""Submitting approved template drafts to WhatsApp and following Meta's review (BW-70).

`submit` creates the template on the business account (or, for one Meta rejected or paused,
edits it in place and sends it for review again). Meta answers with its id; the draft is then
`submitted`, pending review. Meta's decision arrives on the signed WhatsApp webhook
(`message_template_status_update`, `template_category_update`) or is read back from the account
with *Check with WhatsApp* (`check`); both go through `apply`.

Once approved, the template goes into templates.yaml with the draft's purpose and value sources,
saved through the holder like any knowledge edit (checked, kept as a version, live at once), so
path.yaml can send it. A status change for a template already in templates.yaml is written there
too, so the Templates page shows it. A rejected or paused draft can be edited (which makes it a
draft again), approved and submitted again; Meta's reason stays on it until then.
"""

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.channels.whatsapp_templates import FetchedTemplates, TemplateSubmitError
from wingman_leads.core import events
from wingman_leads.db.models import KnowledgePull, TemplateDraft
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace
from wingman_leads.db.workspaces import WorkspaceLocks
from wingman_leads.knowledge.check import TEMPLATES_FILE
from wingman_leads.knowledge.github import GitHubError
from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED, KnowledgeHolder
from wingman_leads.knowledge.loader import load_templates
from wingman_leads.knowledge.models import Template
from wingman_leads.knowledge.templates_refresh import to_yaml
from wingman_leads.setup_agent import draft_store
from wingman_leads.setup_agent.drafts import Draft, meta_payload

log = logging.getLogger(__name__)

SUBMITTED = draft_store.SUBMITTED
# Meta's statuses on which the owner can change the template and send it again.
CAN_RESUBMIT = draft_store.CAN_RESUBMIT
DECIDED = {"approved", "rejected", "disabled"}
NOT_APPROVED = "Approve the draft before submitting it."
NO_CREDENTIALS = (
    "Wingman can't submit templates: set WHATSAPP_ACCESS_TOKEN and WHATSAPP_BUSINESS_ACCOUNT_ID."
)
RECATEGORISED = (
    "Meta changed the category from {before} to {after}. The category sets what each message "
    "costs: marketing messages cost more than utility ones."
)

# Meta's webhook events for a template, as Wingman's statuses. FLAGGED (low quality, may be
# paused) changes nothing until Meta pauses it; anything else Meta sends is logged and ignored.
_EVENTS = {
    "APPROVED": "approved",
    "REINSTATED": "approved",
    "PENDING": "pending",
    "IN_APPEAL": "pending",
    "REJECTED": "rejected",
    "PAUSED": "paused",
    "DISABLED": "disabled",
    "PENDING_DELETION": "disabled",
    "DELETED": "disabled",
}


@dataclass(frozen=True)
class TemplateUpdate:
    """One thing Meta said about a template: its status (with a reason), or its category."""

    meta_id: str | None
    name: str | None
    language: str | None
    status: str | None = None
    reason: str | None = None
    category: str | None = None

    @classmethod
    def from_event(cls, event: str, **fields) -> "TemplateUpdate | None":
        status = _EVENTS.get(event.upper())
        if status is None:
            log.info("WhatsApp template event %s ignored", event)
            return None
        return cls(status=status, **fields)


@dataclass(frozen=True)
class Decision:
    """A submitted draft Meta decided on, for telling the owner."""

    draft_id: int
    name: str
    status: str
    reason: str | None


SUBMISSION_KIND = "template_submission"


def submit(
    session: Session, row: TemplateDraft, source, now: datetime, revision: int | None = None
) -> list[str]:
    """Send an approved draft to Meta. On a refusal, Meta's reason; nothing is marked."""
    if source is None or not hasattr(source, "create"):
        return [NO_CREDENTIALS]
    with draft_store.CHANGING(row.workspace_id):
        try:
            draft_store._check(session, row, revision)
        except draft_store.Stale as exc:
            return [str(exc)]
        if row.state != draft_store.APPROVED or row.draft is None:
            return [NOT_APPROVED]
        payload = meta_payload(Draft.model_validate(row.draft))
        try:
            if row.meta_id and row.meta_status in CAN_RESUBMIT:
                result = source.update(row.meta_id, payload)
            else:
                result = source.create(payload)
        except TemplateSubmitError as exc:
            return [str(exc)]
        row.state = SUBMITTED
        row.meta_id = result.meta_id
        row.meta_status = result.status
        row.meta_reason = None
        row.decided_at = None
        row.submitted_at = now
        row.added_version = None  # this submission isn't in templates.yaml yet
        row.added_pull_id = None
        asked = row.draft["category"]
        row.meta_category = result.category if result.category not in (None, asked) else None
        # Wingman's own submission, not a decision of Meta's: nothing to announce.
        row.announced = announced(row)
        draft_store._changed(row, now)
        session.commit()
        return []


def apply(
    session: Session,
    holder: KnowledgeHolder,
    update: TemplateUpdate,
    now: datetime,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> Decision | None:
    """Record what Meta said on the workspace's draft it is about (if any) and in templates.yaml,
    which `holder` holds. Returns the decision when a submitted draft was just approved, rejected
    or disabled."""
    with _APPLY(workspace_id):
        decision = None
        before = None
        with draft_store.CHANGING(workspace_id):
            row = _find(session, update, workspace_id)
            if row is not None:
                session.refresh(row)
                before = {f: getattr(row, f) for f in _REVIEW_FIELDS}
                decision = _on_draft(row, update, now)
                session.commit()
        try:
            _on_file(session, holder, update, row, now)
        except TemplatesFileNotSaved as exc:
            if holder.repo is not None and row is not None:
                # Repo mode (BW-116): the file change is a pull request, which GitHub trouble
                # or a conflict can hold up for long. Keep Meta's decision on the draft and
                # answer Meta; the draft says what to do (a refresh brings the status in).
                # With no draft there is nowhere to keep it: the error below fails the webhook,
                # so Meta delivers it again.
                log.warning("Meta's update not in a knowledge PR: %s", exc)
                with draft_store.CHANGING(workspace_id):
                    session.refresh(row)
                    row.error = (
                        "Meta's decision is recorded, but no pull request has it yet ("
                        + str(exc)[:80]
                        + "). Refresh the templates to bring it in."
                    )[:200]
                    draft_store._changed(row, now)
                    session.commit()
                _announce(session, row, now)
                return decision
            if row is not None:
                # Undo the draft's change so Meta's redelivery is seen as new: the file is
                # written and the owner told then.
                with draft_store.CHANGING(workspace_id):
                    session.refresh(row)
                    for field, value in before.items():
                        setattr(row, field, value)
                    row.error = f"Meta's update isn't in templates.yaml yet: {exc}"
                    draft_store._changed(row, now)
                    session.commit()
            raise
        if row is not None:
            _announce(session, row, now)
        return decision


def announced(row: TemplateDraft) -> str:
    """The draft's Meta status and category, as `TemplateDraft.announced` keeps them."""
    return f"{row.meta_status}|{row.meta_category or ''}"


def _announce(session: Session, row: TemplateDraft, now: datetime) -> None:
    """`template.status_changed` (BW-89), once the update is on the draft and in templates.yaml,
    for a status or category not sent yet. The event and the mark are one commit: a retried
    webhook sends nothing twice, and a decision committed before Wingman stopped is sent when
    Meta delivers it again (or Check with WhatsApp reads it)."""
    with draft_store.CHANGING(row.workspace_id):
        session.refresh(row)
        if row.meta_status is None or row.announced == announced(row):
            return
        row.announced = announced(row)
        _event(session, row, now)
        session.commit()


def _event(session: Session, row: TemplateDraft, now: datetime) -> None:
    d = row.draft or {}
    events.emit_global(
        session,
        "template.status_changed",
        {
            "draft_id": row.id,
            "name": d.get("name"),
            "language": d.get("language"),
            "meta_id": row.meta_id,
            "status": row.meta_status,
            "reason": row.meta_reason,
            "category": row.meta_category or d.get("category"),
            "recategorised": row.meta_category is not None,
        },
        now,
        workspace_id=row.workspace_id,
    )


_REVIEW_FIELDS = ("meta_status", "meta_reason", "meta_category", "decided_at")


def check(
    session: Session,
    holder: KnowledgeHolder,
    source,
    now: datetime,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> list[Decision]:
    """Read every template from the workspace's account (`source`) and apply the status of each
    draft it submitted: the fallback when a webhook didn't arrive. Raises TemplatesFetchError."""
    fetched: FetchedTemplates = source.fetch()
    by_id = {t.meta_id: t for t in fetched.templates if t.meta_id}
    by_key = {(t.name, t.language): t for t in fetched.templates}
    rows = session.scalars(
        for_workspace(select(TemplateDraft), TemplateDraft, workspace_id).where(
            TemplateDraft.state == SUBMITTED
        )
    ).all()
    decisions = []
    for row in rows:
        name, language = (row.draft or {}).get("name"), (row.draft or {}).get("language")
        found = by_id.get(row.meta_id) or by_key.get((name, language))
        if found is None:
            continue
        for update in (
            TemplateUpdate(found.meta_id, found.name, found.language, category=found.category),
            TemplateUpdate(found.meta_id, found.name, found.language, status=found.status),
        ):
            try:
                decision = apply(session, holder, update, now, workspace_id)
            except TemplatesFileNotSaved as exc:
                exc.decisions = decisions  # the ones made before it, still to be told
                raise
            if decision is not None:
                decisions.append(decision)
    return decisions


def as_template(row: TemplateDraft, status: str) -> Template:
    """The draft as templates.yaml keeps it, with its purpose and value sources."""
    d = row.draft or {}
    return Template.model_validate(
        {
            "name": d["name"],
            "language": d["language"],
            "status": status,
            "category": row.meta_category or d["category"],
            "meta_id": row.meta_id,
            "purpose": row.purpose,
            "header_format": "text" if d.get("header") else None,
            "header": d.get("header", ""),
            "body": d["body"],
            "footer": d.get("footer", ""),
            "buttons": [
                {k: v for k, v in b.items() if v is not None} for b in d.get("buttons", [])
            ],
            "variables": d.get("variables", []),
        }
    )


def _find(session: Session, update: TemplateUpdate, workspace_id: int) -> TemplateDraft | None:
    """The draft Meta's update is about: by Meta's id, or else a submitted draft by name and
    language (a webhook for a template edited in WhatsApp Manager may carry only those)."""
    if update.meta_id:
        row = session.scalars(
            for_workspace(select(TemplateDraft), TemplateDraft, workspace_id)
            .where(TemplateDraft.meta_id == update.meta_id)
            .where(TemplateDraft.state != draft_store.DISCARDED)
            .order_by(TemplateDraft.id.desc())
        ).first()
        if row is not None:
            return row
    if not update.name:
        return None
    for row in session.scalars(
        for_workspace(select(TemplateDraft), TemplateDraft, workspace_id)
        .where(TemplateDraft.state == SUBMITTED)
        .order_by(TemplateDraft.id.desc())
    ):
        d = row.draft or {}
        if d.get("name") == update.name and d.get("language") == update.language:
            return row
    return None


def _on_draft(row: TemplateDraft, update: TemplateUpdate, now: datetime) -> Decision | None:
    if update.category is not None:
        asked = (row.draft or {}).get("category")
        category = update.category.lower()
        row.meta_category = None if category == asked else category
        draft_store._changed(row, now)
    if update.status is None or update.status == row.meta_status:
        return None
    row.meta_status = update.status
    if update.status == "pending":
        row.meta_reason = None
    elif update.reason or update.status != "approved":
        row.meta_reason = update.reason
    else:
        row.meta_reason = None
    draft_store._changed(row, now)
    if update.status in DECIDED:
        row.decided_at = now
        return Decision(row.id, row.draft["name"], update.status, row.meta_reason)
    return None


class TemplatesFileNotSaved(Exception):
    """Meta's update couldn't be written into templates.yaml (it kept changing, or the save
    failed); the caller should let Meta deliver it again."""


# One Meta update at a time, from the draft to the file, so the file ends with the last update
# the draft has. Edits made elsewhere (the editor, a refresh) are caught by the holder's version
# check and retried. One lock a workspace: in repo mode GitHub answers meanwhile.
_APPLY = WorkspaceLocks()
FILE_ATTEMPTS = 3


def _on_file(
    session: Session,
    holder: KnowledgeHolder,
    update: TemplateUpdate,
    row: TemplateDraft | None,
    now: datetime,
) -> None:
    """Write the change into templates.yaml: the new status or category of a template listed
    there, and an approved draft that isn't there yet. Raises TemplatesFileNotSaved if it
    can't be saved."""
    if row is not None and holder.repo is not None and row.added_version is None:
        _settle_pull(session, holder, row, now)
    for _ in range(FILE_ATTEMPTS):
        result, drafted = _write_file(holder, update, row)
        if result is None or result.errors != [CHANGED_SINCE_OPENED]:
            break
    if result is not None and not result.ok:
        raise TemplatesFileNotSaved("; ".join(result.errors))
    if row is None:
        return
    if update.status == "approved" and row.added_version is None:
        with draft_store.CHANGING(row.workspace_id):
            session.refresh(row)
            if holder.repo is None:
                # Written now, or already there as approved: this submission is published.
                row.added_version = result.version if result is not None else holder.current.version
            elif drafted and result is not None and result.pull is not None:
                # Repo mode (BW-116): written into a PR, and in templates.yaml once it merges.
                row.added_pull_id = result.pull.id
            row.error = None
            draft_store._changed(row, now)
            session.commit()
    elif row.error:
        with draft_store.CHANGING(row.workspace_id):
            session.refresh(row)
            row.error = None
            draft_store._changed(row, now)
            session.commit()


def _settle_pull(
    session: Session, holder: KnowledgeHolder, row: TemplateDraft, now: datetime
) -> None:
    """Repo mode: an approved submission written into a PR is published once that PR merged
    (recorded before the file step, so the submitted version never goes back over the owner's
    edits made since: once per submission, as with a folder); one closed unmerged is written
    again. A template that went live some other way counts only if it is the submission as
    approved (a refresh's bare copy has no purpose or sources)."""
    pull = (
        get_in_workspace(session, KnowledgePull, row.added_pull_id, row.workspace_id)
        if row.added_pull_id
        else None
    )
    with draft_store.CHANGING(row.workspace_id):
        session.refresh(row)
        if pull is not None and pull.state == "merged":
            row.added_version = holder.current.version
        elif pull is not None and pull.state == "closed":
            row.added_pull_id = None
        elif pull is None and row.meta_status == "approved" and _live_is_submitted(holder, row):
            row.added_version = holder.current.version
        else:
            return
        draft_store._changed(row, now)
        session.commit()


def _live_is_submitted(holder: KnowledgeHolder, row: TemplateDraft) -> bool:
    """Whether the live templates.yaml has this submission exactly as Meta approved it."""
    drafted = as_template(row, "approved")
    content = holder.read_file(TEMPLATES_FILE)[0]
    return any(t.model_dump() == drafted.model_dump() for t in load_templates(content or b""))


def _write_file(holder: KnowledgeHolder, update: TemplateUpdate, row: TemplateDraft | None):
    """One attempt: the holder's result (None when the file needs no change), and whether it
    puts the submitted template in."""
    try:
        content, version = holder.read_change_file(SUBMISSION_KIND, TEMPLATES_FILE)
    except GitHubError as exc:
        raise TemplatesFileNotSaved(str(exc)) from None
    templates = load_templates(content or b"")
    name = update.name or ((row.draft or {}).get("name") if row else None)
    language = update.language or ((row.draft or {}).get("language") if row else None)
    match = next(
        (
            t
            for t in templates
            if (update.meta_id and t.meta_id == update.meta_id)
            or (t.name == name and t.language == language)
        ),
        None,
    )
    changed = put = False
    if match is not None:
        if update.status and match.status != update.status:
            match.status, changed = update.status, True
        if update.category and match.category != update.category.lower():
            match.category, changed = update.category.lower(), True
        if (
            row is not None
            and update.status == "approved"
            and row.added_version is None
            and row.added_pull_id is None
        ):
            # Once per submission, so later approvals leave the owner's edits alone. Meta
            # approved what the draft sent: its content, purpose and sources replace an older
            # version of the template (paused, edited and resubmitted) or a refresh's bare copy.
            drafted = as_template(row, "approved")
            if drafted.model_dump() != match.model_dump():
                templates[templates.index(match)] = drafted
                changed = put = True
    elif row is not None and update.status == "approved":
        templates.append(as_template(row, "approved"))
        changed = put = True
    if not changed:
        return None, False
    label = f"{name} ({language})" if name else "a submitted template"
    result = holder.write_change(
        SUBMISSION_KIND,
        TEMPLATES_FILE,
        to_yaml(templates),
        version,
        f"Meta's decision on {label}",
        f"Meta decided on {label}, a template submitted from Wingman: templates.yaml takes "
        f"its status ({update.status or 'unchanged'}) and, once approved, the template as it "
        "was submitted.",
    )
    return result, put


def tell(notifier, base_url: str, decisions: list[Decision]) -> None:
    """Tell the owner Meta decided on a template they submitted. Call after the commit; never
    raises."""
    base = base_url.rstrip("/")
    for d in decisions:
        words = {
            "approved": f"WhatsApp approved {d.name}. It's in your templates and ready to use.",
            "rejected": f"WhatsApp rejected {d.name}"
            + (f": {d.reason}" if d.reason else ".")
            + " You can change it and submit it again.",
            "disabled": f"WhatsApp disabled {d.name}" + (f": {d.reason}" if d.reason else "."),
        }[d.status]
        try:
            notifier.notify("Template " + d.status, words, f"{base}/setup#draft-{d.draft_id}")
        except Exception as error:
            log.warning("template decision not sent (%s)", type(error).__name__)


def meta_reasons(
    session: Session, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> dict[tuple[str, str], str]:
    """Meta's reason for each submitted template it rejected, paused or disabled, by name and
    language, for the Templates page."""
    found: dict[tuple[str, str], str] = {}
    rows = session.scalars(
        for_workspace(select(TemplateDraft), TemplateDraft, workspace_id)
        .where(TemplateDraft.meta_reason.is_not(None))
        .where(TemplateDraft.state != draft_store.DISCARDED)
        .order_by(TemplateDraft.id)
    )
    for row in rows:
        d = row.draft or {}
        if d.get("name") and row.meta_status in ("rejected", "paused", "disabled"):
            found[(d["name"], d.get("language", ""))] = row.meta_reason
    return found
