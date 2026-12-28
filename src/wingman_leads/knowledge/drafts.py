"""Knowledge drafts (BW-113): in repo mode, the owner's edits are commits on one draft branch,
checked like any save but not live. Leads keep getting the live knowledge until the draft is
published and merged on GitHub (BW-115).

One draft per Wingman, kept as a `KnowledgeDraft` row with the draft's text of each file it
changes. A save checks the whole draft set (the live files with the draft's changes) with
`check_knowledge`, refuses a stale edit, commits through GitHub's Git Data API and only then
records the new head: a GitHub failure leaves the row as it was, never pointing at a commit
that doesn't exist. Operations run one at a time under the store's own lock; GitHub is called
under it but never under the holder's lock.

When a sync makes a new base commit live, `reconcile()` rebases the draft: a draft file the base
didn't change is recommitted on the new base; one the base changed too marks the draft
`conflict` (its branch kept), until the owner saves that file again, which takes their version.
A file the draft no longer changes (the base now says the same) drops out; an empty draft is
removed. Every change to the row sends `knowledge.draft_changed` in the same transaction.
"""

import difflib
import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.db.base import utcnow
from wingman_leads.db.models import KnowledgeDraft
from wingman_leads.knowledge.github import Author, GitHubError, GitHubUnreachable
from wingman_leads.knowledge.loader import FILES, OFFERINGS_FILE, file_version
from wingman_leads.knowledge.models import KnowledgeError

log = logging.getLogger(__name__)

NOT_SYNCED = (
    "The knowledge hasn't been synced from its repo yet, so there is no base to edit on. "
    "Press Reload on the Settings page once GitHub can be reached."
)
UNKNOWN_OUTCOME = (
    "GitHub didn't answer in time, so it isn't known whether the edit reached the draft branch. "
    "Nothing was recorded; open the file again and save once more."
)


@dataclass(frozen=True)
class DraftFile:
    name: str
    live: str | None  # the live file's text (None: it doesn't exist)
    draft: str | None  # the draft's text (None: the draft deletes it)
    diff: str  # a unified diff from live to draft
    conflict: bool = False


@dataclass(frozen=True)
class DraftView:
    branch: str
    base_commit: str
    head_commit: str
    state: str
    version: str | None
    problems: list[str]
    changed: list[str]
    conflicts: list[str]
    files: list[DraftFile]
    updated_at: datetime
    created_at: datetime

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass(frozen=True)
class DraftResult:
    """What a draft operation did: the same shape as `holder.ReloadResult` for the routes."""

    ok: bool
    version: str  # the draft set's version when it passes; the live version otherwise
    errors: list[str] = field(default_factory=list)
    code: str | None = None


class DraftStore:
    def __init__(
        self,
        holder,
        sessions: sessionmaker[Session],
        writer,
        *,
        branch: str,
        folder: str,
        author: Author,
    ):
        self._holder = holder
        self._sessions = sessions
        self._writer = writer
        self.branch = branch
        self._folder = folder
        self._author = author
        self._lock = threading.Lock()

    # -- reading ---------------------------------------------------------------------------------

    def view(self) -> DraftView | None:
        with self._sessions() as session:
            row = _row(session)
            if row is None:
                return None
            _, live = self._holder.live_snapshot()
            return _view(row, live)

    def draft_set(self) -> dict[str, bytes]:
        """The live files with the draft's changes on top (the live files with no draft)."""
        with self._sessions() as session:
            row = _row(session)
            files = dict(row.files) if row is not None else {}
        _, live = self._holder.live_snapshot()
        return _overlay(live, files)

    def offerings_url(self) -> str | None:
        """Where the draft set takes its offerings from."""
        return self._holder.offerings_url_of(self.draft_set())

    def read_file(self, name: str) -> tuple[bytes | None, str, bool]:
        """`name` as the editor should open it: the draft's text when the draft changes it, the
        live file's otherwise; its `file_version`; and whether it is the draft's."""
        with self._sessions() as session:
            row = _row(session)
            if row is not None and name in row.files:
                content = _bytes(row.files[name])
                return content, file_version(content), True
        _, live = self._holder.live_snapshot()
        content = live.get(name)
        return content, file_version(content), False

    # -- changing --------------------------------------------------------------------------------

    def save(self, name: str, content: bytes, opened: str) -> DraftResult:
        """Put `content` as `name` into the draft, if the draft set with it passes the checks."""
        from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED, OFFERINGS_FROM_API

        if name not in FILES:
            return self._refused([f"{name!r} is not one of the knowledge files"])
        with self._lock:
            base, live = self._holder.live_snapshot()
            if base is None:
                return self._refused([NOT_SYNCED])
            with self._sessions() as session:
                row = _row(session)
                draft_files = dict(row.files) if row is not None else {}
            current = _bytes(draft_files[name]) if name in draft_files else live.get(name)
            if file_version(current) != opened:
                return self._refused([CHANGED_SINCE_OPENED])
            # The draft's own settings say where its offerings come from, not the live ones.
            draft_set = _overlay(live, draft_files)
            if name == OFFERINGS_FILE and self._holder.offerings_url_of(draft_set) is not None:
                return self._refused([OFFERINGS_FROM_API])
            return self._commit(
                row, base, live, {name: content}, f"Knowledge: {name} edited in Wingman", name
            )

    def restore(self, files: Mapping[str, str]) -> DraftResult:
        """Put a kept version's files into the draft, as one commit (a file the version didn't
        have is deleted)."""
        unknown = sorted(n for n in files if n not in FILES)
        if unknown:
            return self._refused([f"{n!r} is not one of the knowledge files" for n in unknown])
        raw = {n: files[n].encode("utf-8") for n in FILES if n in files}
        with self._lock:
            base, live = self._holder.live_snapshot()
            if base is None:
                return self._refused([NOT_SYNCED])
            with self._sessions() as session:
                row = _row(session)
            draft = _overlay(live, row.files if row is not None else {})
            changes = {n: raw.get(n) for n in FILES if raw.get(n) != draft.get(n)}
            if not changes:
                version = row.version if row is not None and row.version else None
                return DraftResult(ok=True, version=version or self._holder.current.version)
            return self._commit(
                row, base, live, changes, "Knowledge: a kept version restored in Wingman", None
            )

    def discard(self) -> DraftResult:
        """Delete the draft branch, then the record. A GitHub failure keeps both."""
        with self._lock:
            with self._sessions() as session:
                row = _row(session)
            return self._remove(row, "knowledge draft discarded")

    def reconcile(self) -> None:
        """After a sync: rebase the draft onto the live base commit, if it moved. Never raises."""
        try:
            with self._lock:
                self._reconcile()
        except Exception as error:
            log.error("knowledge draft not rebased: %s", type(error).__name__)

    # -- inside the lock -------------------------------------------------------------------------

    def _commit(
        self,
        row: KnowledgeDraft | None,
        base: str,
        live: Mapping[str, bytes],
        changes: Mapping[str, bytes | None],
        message: str,
        saved: str | None,
    ) -> DraftResult:
        """Check the draft set with `changes`, commit them and record the new head.

        What conflicts is worked out here from the live files, never taken from the row: a
        sync may have made a new base live without its reconcile having run yet."""
        files = dict(row.files) if row is not None else {}
        bases = dict(row.bases) if row is not None else {}
        for name, content in changes.items():
            files[name] = _text(content)
            # The owner's save of a file settles a conflict over it: theirs wins, on this base.
            bases[name] = file_version(live.get(name))
        files, bases, conflicts = _settle(files, bases, live)
        if not files:
            # Every file is back to what is live: there is no draft left.
            return self._remove(row, "knowledge draft: every file is back to live; removed")
        draft_set = _overlay(live, files)
        try:
            knowledge = self._holder.check_set(draft_set)
        except KnowledgeError as exc:
            return self._refused(exc.errors)

        on_base = row is None or row.base_commit == base
        if on_base:
            parent = row.head_commit if row is not None else base
            commit_changes = changes
        elif not conflicts:
            # The base moved and nothing conflicts: rebuild every draft file on it.
            parent = base
            commit_changes = {n: _bytes(t) for n, t in files.items()}
        else:
            # Still conflicted: keep building on the branch as it is.
            parent = row.head_commit
            commit_changes = changes
            base = row.base_commit
        try:
            head = self._writer.commit_files(
                parent, self._folder, commit_changes, message, self._author
            )
            # An existing draft keeps its own branch, even if KNOWLEDGE_DRAFT_BRANCH changed.
            self._writer.set_branch(row.branch if row is not None else self.branch, head)
        except GitHubUnreachable as exc:
            log.warning("knowledge draft: %s", exc)
            return self._refused([UNKNOWN_OUTCOME, str(exc)], code="github")
        except GitHubError as exc:
            log.warning("knowledge draft not saved: %s", exc)
            return self._refused([str(exc)], code="github")

        changed = [n for n in FILES if n in files and _bytes(files[n]) != live.get(n)]
        with self._sessions() as session:
            stored = _row(session)
            now = utcnow()
            if stored is None:
                stored = KnowledgeDraft(branch=self.branch, created_at=now)
                session.add(stored)
            stored.base_commit = base
            stored.head_commit = head
            stored.files = files
            stored.bases = bases
            stored.changed = changed
            stored.version = knowledge.version
            stored.problems = []
            stored.conflicts = conflicts
            stored.state = "conflict" if conflicts else "open"
            stored.updated_at = now
            session.flush()
            _announce(session, changed, knowledge.version, [], stored.state, now)
            session.commit()
        log.info("knowledge draft: %s committed (%s)", saved or "restored files", head[:7])
        return DraftResult(ok=True, version=knowledge.version)

    def _reconcile(self) -> None:
        base, live = self._holder.live_snapshot()
        if base is None:
            return
        with self._sessions() as session:
            row = _row(session)
            if row is None or row.base_commit == base:
                return
            files = dict(row.files)
            bases = dict(row.bases)
            old_conflicts = list(row.conflicts)
        files, bases, conflicts = _settle(files, bases, live)
        if not files:
            self._remove(row, "knowledge draft emptied by the new base; removed")
            return

        draft_set = _overlay(live, files)
        try:
            version, problems = self._holder.check_set(draft_set).version, []
        except KnowledgeError as exc:
            version, problems = None, exc.errors
        changed = [n for n in FILES if n in files and _bytes(files[n]) != live.get(n)]
        head, new_base = row.head_commit, row.base_commit
        if not conflicts:
            try:
                head = self._writer.commit_files(
                    base,
                    self._folder,
                    {n: _bytes(t) for n, t in files.items()},
                    "Knowledge: draft rebased in Wingman onto the new base",
                    self._author,
                )
                self._writer.set_branch(row.branch, head)
            except GitHubError as exc:
                log.warning("knowledge draft not rebased: %s", exc)
                return
            new_base = base
        elif (files, bases, conflicts, problems) == (
            dict(row.files),
            dict(row.bases),
            old_conflicts,
            list(row.problems),
        ):
            return  # still conflicted, and nothing about the draft changed
        with self._sessions() as session:
            stored = _row(session)
            if stored is None:
                return
            now = utcnow()
            stored.base_commit = new_base
            stored.head_commit = head
            stored.files = files
            stored.bases = bases
            stored.changed = changed
            stored.version = version
            stored.problems = problems
            stored.conflicts = conflicts
            stored.state = "conflict" if conflicts else "open"
            stored.updated_at = now
            session.flush()
            _announce(session, changed, version, problems, stored.state, now)
            session.commit()
        if conflicts:
            log.warning("knowledge draft conflicts with the new base: %s", ", ".join(conflicts))
        else:
            log.info("knowledge draft rebased onto %s", base[:7])

    def _remove(self, row: KnowledgeDraft | None, why: str) -> DraftResult:
        """Delete the branch, then the record, of a draft with nothing left in it."""
        if row is None:
            return DraftResult(ok=True, version=self._holder.current.version)
        try:
            self._writer.delete_branch(row.branch)
        except GitHubError as exc:
            log.warning("empty knowledge draft's branch not deleted: %s", exc)
            return self._refused([str(exc)], code="github")
        with self._sessions() as session:
            stored = _row(session)
            if stored is not None:
                session.delete(stored)
                _announce(session, [], None, [], "discarded", utcnow())
                session.commit()
        log.info(why)
        return DraftResult(ok=True, version=self._holder.current.version)

    def _refused(self, errors: list[str], code: str | None = None) -> DraftResult:
        return DraftResult(ok=False, version=self._holder.current.version, errors=errors, code=code)


def _row(session: Session) -> KnowledgeDraft | None:
    return session.scalars(select(KnowledgeDraft).order_by(KnowledgeDraft.id).limit(1)).first()


def _settle(
    files: Mapping[str, str | None], bases: Mapping[str, str], live: Mapping[str, bytes]
) -> tuple[dict[str, str | None], dict[str, str], list[str]]:
    """The draft's files against the live ones: a file that now says what live does drops out
    (with its base), and one whose live copy changed since the draft took it conflicts."""
    kept, kept_bases, conflicts = {}, {}, []
    for name, text in files.items():
        if _bytes(text) == live.get(name):
            continue
        kept[name] = text
        kept_bases[name] = bases.get(name, "")
        if file_version(live.get(name)) != kept_bases[name]:
            conflicts.append(name)
    return kept, kept_bases, [n for n in FILES if n in conflicts]


def _overlay(live: Mapping[str, bytes], files: Mapping[str, str | None]) -> dict[str, bytes]:
    """The live files with the draft's changes on top (None removes a file)."""
    out = dict(live)
    for name, text in files.items():
        if text is None:
            out.pop(name, None)
        else:
            out[name] = text.encode("utf-8")
    return out


def _bytes(text: str | None) -> bytes | None:
    return text.encode("utf-8") if text is not None else None


def _text(content: bytes | None) -> str | None:
    return content.decode("utf-8", errors="replace") if content is not None else None


def _view(row: KnowledgeDraft, live: Mapping[str, bytes]) -> DraftView:
    files = []
    for name in row.changed:
        before = _text(live.get(name))
        after = row.files.get(name)
        diff = "\n".join(
            difflib.unified_diff(
                (before or "").splitlines(),
                (after or "").splitlines(),
                fromfile=f"live/{name}",
                tofile=f"draft/{name}",
                lineterm="",
            )
        )
        files.append(DraftFile(name, before, after, diff, conflict=name in row.conflicts))
    return DraftView(
        branch=row.branch,
        base_commit=row.base_commit,
        head_commit=row.head_commit,
        state=row.state,
        version=row.version,
        problems=list(row.problems),
        changed=list(row.changed),
        conflicts=list(row.conflicts),
        files=files,
        updated_at=row.updated_at,
        created_at=row.created_at,
    )


def _announce(
    session: Session,
    files: list[str],
    version: str | None,
    problems: list[str],
    state: str,
    at: datetime,
) -> None:
    from wingman_leads.core import events  # core imports knowledge

    events.emit_global(
        session,
        "knowledge.draft_changed",
        {
            "files": files,
            "version": version,
            "checks": "failed" if problems else "passed",
            "state": state,
        },
        at,
    )
