"""Reviewing a setup proposal (BW-68): its changes, each approved or rejected on its own.

A proposal (decision 86) holds the full text of templates.yaml and path.yaml as they would be.
The Setup page splits it into changes the owner decides on separately: one per template (its
purpose and variable sources, in one language) and one for the whole conversion path, whose
stages only make sense together.

Approving goes through `KnowledgeHolder.save`, like any edit: the file with the change, together
with every file already live (and so every change already approved), must pass the checks, and
then it is written, kept as a version and live at once. A change that doesn't pass is refused with
the reasons and stays open. Rejecting writes nothing.

A proposal is out of date once its files changed on disk other than through its own approvals: it
remembers the `file_version` it expects of each file (`seen`), as it was when the proposal was made
and then after each of its approvals. Out of date, nothing in it can be approved; run setup again.
"""

from dataclasses import dataclass, field
from datetime import datetime

import yaml
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.db.models import SetupProposal
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.db.workspaces import WorkspaceLocks
from wingman_leads.knowledge.check import PATH_FILE, TEMPLATES_FILE
from wingman_leads.knowledge.github import GitHubConflict, GitHubError
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import file_version, load_templates
from wingman_leads.knowledge.models import ConversionPath, KnowledgeError, Template
from wingman_leads.knowledge.templates_refresh import to_yaml
from wingman_leads.setup_agent.proposal import file_diff

PATH = "path"
OPEN, APPROVED, REJECTED = "open", "approved", "rejected"

OUT_OF_DATE = (
    "Out of date: a knowledge file changed after this proposal was made, so its changes can't be "
    "approved. Run setup again for a proposal of the files as they are now."
)
NOT_LATEST = "Only the latest proposal can be approved. Run setup again, or open the latest one."

Key = tuple[str, str]  # (name, language)

# Decisions are made one at a time, each on a fresh copy of its proposal: two tabs deciding at once
# would otherwise each replace the decisions JSON with their own stale copy. Wingman is one process
# (decision 77), so a lock is enough. One a workspace: approving can wait on GitHub.
_DECIDING = WorkspaceLocks()


TEMPLATES_KIND = "setup_templates"
PATH_KIND = "setup_path"


@dataclass(frozen=True)
class Change:
    id: str  # "template:<name>:<language>", or "path"
    file: str
    title: str
    reason: str
    diff: str
    state: str = OPEN
    # A template change:
    key: Key | None = None
    purpose: str | None = None
    variables: list[tuple[str, str, str | None]] = field(default_factory=list)  # part, key, source
    # The path change: the path as proposed (None if it doesn't load), each stage's reason.
    path: ConversionPath | None = None
    stage_reasons: dict[str, str] = field(default_factory=dict)

    @property
    def is_template(self) -> bool:
        return self.key is not None


@dataclass(frozen=True)
class Outcome:
    ok: bool
    errors: list[str] = field(default_factory=list)
    # The change the errors are about, when they are about one.
    change: str | None = None
    # In repo mode, the pull requests an approval opened or updated (BW-116).
    pulls: list = field(default_factory=list)
    # "github" when GitHub refused or didn't answer (repo mode).
    code: str | None = None


def template_id(key: Key) -> str:
    return f"template:{key[0]}:{key[1]}"


def changes(row: SetupProposal) -> list[Change]:
    """The proposal's changes, templates first in file order, then the path."""
    decided = row.decisions or {}
    found = [*_template_changes(row), *_path_change(row)]
    return [
        Change(**{**c.__dict__, "state": decided.get(c.id, {}).get("state", OPEN)}) for c in found
    ]


def _templates(text: str | None) -> list[Template]:
    if text is None:
        return []
    try:
        return load_templates(text.encode("utf-8"))
    except KnowledgeError:
        return []


def _template_changes(row: SetupProposal) -> list[Change]:
    entry = row.files.get(TEMPLATES_FILE)
    if not entry:
        return []
    before = _templates(entry["before"])
    after = {(t.name, t.language): t for t in _templates(entry["after"])}
    reasons = {r["what"].split(":")[0]: r["reason"] for r in row.reasons}
    found = []
    for t in before:
        key = (t.name, t.language)
        proposed = after.get(key)
        if proposed is None or _labels(proposed) == _labels(t):
            continue
        diff = file_diff(
            TEMPLATES_FILE,
            to_yaml(before).decode(),
            to_yaml(_relabel(before, after, {key})).decode(),
        )
        found.append(
            Change(
                id=template_id(key),
                file=TEMPLATES_FILE,
                title=t.name,
                reason=reasons.get(f"{t.name} ({t.language})", ""),
                diff=diff,
                key=key,
                purpose=proposed.purpose,
                variables=[(v.part, v.key, v.source) for v in proposed.variables],
            )
        )
    return found


def _path_change(row: SetupProposal) -> list[Change]:
    entry = row.files.get(PATH_FILE)
    if not entry:
        return []
    try:
        path = ConversionPath.model_validate(yaml.safe_load(entry["after"]))
    except (yaml.YAMLError, ValidationError, ValueError):
        path = None
    reasons = {r["what"]: r["reason"] for r in row.reasons}
    stage_reasons = {
        s.id: reasons.get(f"stage {s.id} ({s.kind})", "") for s in (path.stages if path else [])
    }
    return [
        Change(
            id=PATH,
            file=PATH_FILE,
            title="Conversion path",
            reason=reasons.get(PATH_FILE, ""),
            diff=row.diffs.get(PATH_FILE, ""),
            path=path,
            stage_reasons=stage_reasons,
        )
    ]


def _labels(t: Template) -> tuple:
    return t.purpose, tuple((v.part, v.key, v.source) for v in t.variables)


def _relabel(templates: list[Template], proposed: dict[Key, Template], keys: set[Key]):
    """`templates` with the purpose and sources of `proposed` for each of `keys`."""
    out = []
    for t in templates:
        key = (t.name, t.language)
        if key in keys and key in proposed:
            t = t.model_copy(deep=True)
            t.purpose = proposed[key].purpose
            sources = {(v.part, v.key): v.source for v in proposed[key].variables}
            for v in t.variables:
                v.source = sources.get((v.part, v.key), v.source)
        out.append(t)
    return out


def latest(session: Session, workspace_id: int = DEFAULT_WORKSPACE_ID) -> SetupProposal | None:
    return session.scalars(
        for_workspace(select(SetupProposal), SetupProposal, workspace_id)
        .order_by(SetupProposal.id.desc())
        .limit(1)
    ).first()


def expected(row: SetupProposal) -> dict[str, str]:
    """The `file_version` each of the proposal's files should have on disk now."""
    seen = dict(row.seen or {})
    for name, entry in row.files.items():
        if name not in seen:
            before = entry["before"]
            seen[name] = file_version(before.encode("utf-8") if before is not None else None)
    return seen


def out_of_date(row: SetupProposal, holder: KnowledgeHolder) -> bool:
    return any(holder.read_file(name)[1] not in _accepted(row, name) for name in expected(row))


def _accepted(row: SetupProposal, name: str) -> set[str]:
    """The versions of `name` the proposal still fits: the one it expects, and in repo mode
    each one it put in a pull request (BW-116), which is what goes live when that merges."""
    pending = {
        d["pending"][name]
        for d in (row.decisions or {}).values()
        if name in (d.get("pending") or {})
    }
    return {expected(row)[name], *pending}


def approve(
    session: Session, row: SetupProposal, holder: KnowledgeHolder, ids: list[str], now: datetime
) -> Outcome:
    """Save the open changes among `ids`: the template changes together, then the path. Each
    save is checked against the file version the proposal expects, so a file edited meanwhile
    (even while this runs) is never overwritten."""
    with _DECIDING(row.workspace_id):
        session.refresh(row)
        return _approve(session, row, holder, ids, now)


def _approve(
    session: Session, row: SetupProposal, holder: KnowledgeHolder, ids: list[str], now: datetime
) -> Outcome:
    refused = _closed(session, row, holder)
    if refused:
        return refused
    wanted = [c for c in changes(row) if c.id in ids and c.state == OPEN]
    templates = [c for c in wanted if c.is_template]
    pulls = []
    if templates:
        version = holder.read_file(TEMPLATES_FILE)[1]
        if version not in _accepted(row, TEMPLATES_FILE):
            return Outcome(ok=False, errors=[OUT_OF_DATE])
        # In repo mode, an earlier approval's open PR is built on, not replaced (BW-116).
        try:
            content, opened = holder.read_change_file(TEMPLATES_KIND, TEMPLATES_FILE)
        except GitHubError as exc:
            code = "conflict" if isinstance(exc, GitHubConflict) else "github"
            return Outcome(ok=False, errors=[str(exc)], change=_one(templates), code=code)
        if out_of_date(row, holder):
            # The read finished a merged PR and synced it: the proposal is judged again.
            return Outcome(ok=False, errors=[OUT_OF_DATE])
        proposed = {(t.name, t.language): t for t in _templates(row.files[TEMPLATES_FILE]["after"])}
        try:
            current = load_templates(content) if content is not None else []
        except KnowledgeError as exc:
            return Outcome(ok=False, errors=exc.errors, change=_one(templates))
        new = to_yaml(_relabel(current, proposed, {c.key for c in templates}))
        result = holder.write_change(
            TEMPLATES_KIND,
            TEMPLATES_FILE,
            new,
            opened,
            "template purposes and sources from the setup agent",
            f"The owner approved the setup agent's proposal #{row.id} for "
            + ", ".join(c.id for c in templates)
            + ": each template's purpose and variable sources.",
        )
        if not result.ok:
            return Outcome(ok=False, errors=result.errors, change=_one(templates), code=result.code)
        # In repo mode nothing is live yet: the files on disk are still the expected ones.
        written = {TEMPLATES_FILE: new} if result.pull is None else None
        pending = {TEMPLATES_FILE: new} if result.pull is not None else None
        _record(session, row, templates, APPROVED, now, written, result.version, pending)
        pulls += [result.pull] if result.pull is not None else []
    path = next((c for c in wanted if not c.is_template), None)
    if path is not None:
        opened = expected(row)[PATH_FILE]
        if holder.repo is not None:
            if holder.read_file(PATH_FILE)[1] not in _accepted(row, PATH_FILE):
                return Outcome(ok=False, errors=[OUT_OF_DATE])
            try:
                opened = holder.read_change_file(PATH_KIND, PATH_FILE, after=TEMPLATES_KIND)[1]
            except GitHubError as exc:
                code = "conflict" if isinstance(exc, GitHubConflict) else "github"
                return Outcome(ok=False, errors=[str(exc)], change=PATH, code=code)
            # The read may have finished a merged PR and synced it: judge the proposal again
            # on what is live now, or its whole path.yaml would undo what that merge brought.
            # An open path PR's path.yaml must be one this proposal put there (or the live one
            # it was made on): the proposal writes the whole file, so any other would be lost.
            if out_of_date(row, holder) or opened not in _accepted(row, PATH_FILE):
                return Outcome(ok=False, errors=[OUT_OF_DATE])
        new = row.files[PATH_FILE]["after"].encode("utf-8")
        result = holder.write_change(
            PATH_KIND,
            PATH_FILE,
            new,
            opened,
            "conversion path from the setup agent",
            f"The owner approved the setup agent's proposal #{row.id} for the conversion "
            "path (path.yaml).",
            after=TEMPLATES_KIND,
        )
        if not result.ok:
            return Outcome(ok=False, errors=result.errors, change=PATH, code=result.code)
        written = {PATH_FILE: new} if result.pull is None else None
        pending = {PATH_FILE: new} if result.pull is not None else None
        _record(session, row, [path], APPROVED, now, written, result.version, pending)
        pulls += [result.pull] if result.pull is not None else []
    return Outcome(ok=True, pulls=pulls)


def reject(
    session: Session, row: SetupProposal, holder: KnowledgeHolder, ids: list[str], now: datetime
) -> Outcome:
    with _DECIDING(row.workspace_id):
        session.refresh(row)
        refused = _closed(session, row, holder)
        if refused:
            return refused
        wanted = [c for c in changes(row) if c.id in ids and c.state == OPEN]
        _record(session, row, wanted, REJECTED, now)
        return Outcome(ok=True)


def open_ids(row: SetupProposal) -> list[str]:
    return [c.id for c in changes(row) if c.state == OPEN]


def _closed(session: Session, row: SetupProposal, holder: KnowledgeHolder) -> Outcome | None:
    newest = latest(session, row.workspace_id)
    if newest is None or newest.id != row.id:
        return Outcome(ok=False, errors=[NOT_LATEST])
    if out_of_date(row, holder):
        return Outcome(ok=False, errors=[OUT_OF_DATE])
    return None


def _one(found: list[Change]) -> str | None:
    return found[0].id if len(found) == 1 else None


def _record(
    session: Session,
    row: SetupProposal,
    decided: list[Change],
    state: str,
    now: datetime,
    written: dict[str, bytes] | None = None,
    version: str | None = None,
    pending: dict[str, bytes] | None = None,
) -> None:
    """Keep the decisions (and, for an approval, the files it wrote, or in repo mode the
    files it put in a pull request) on the proposal. New dicts, so the JSON columns are seen
    as changed."""
    decisions = dict(row.decisions or {})
    for c in decided:
        decisions[c.id] = {"state": state, "at": now.isoformat(), "version": version}
        if pending:
            decisions[c.id]["pending"] = {n: file_version(b) for n, b in pending.items()}
    row.decisions = decisions
    if written:
        row.seen = {**expected(row), **{n: file_version(b) for n, b in written.items()}}
    session.commit()
