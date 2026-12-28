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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.db.base import utcnow
from wingman_leads.db.models import KnowledgeDraft, KnowledgePull
from wingman_leads.knowledge.github import (
    Author,
    GitHubConflict,
    GitHubError,
    GitHubRejected,
    GitHubUnreachable,
    PullRequest,
)
from wingman_leads.knowledge.loader import FILES, OFFERINGS_FILE, file_version
from wingman_leads.knowledge.models import KnowledgeError

log = logging.getLogger(__name__)

NOT_SYNCED = (
    "The knowledge hasn't been synced from its repo yet, so there is no base to edit on. "
    "Press Reload on the Settings page once GitHub can be reached."
)
NO_DRAFT = "There is no knowledge draft to publish."
NOT_REBASED = (
    "The draft couldn't be rebased onto the newest base, so it wasn't published. Try again "
    "once GitHub can be reached."
)
PUBLISH_UNKNOWN = (
    "GitHub didn't answer in time, so it isn't known whether the pull request was opened. "
    "Wingman will look it up by branch on its next check rather than open a second one."
)
PUBLISH_PENDING = (
    "A pull request for the draft may already be open: GitHub didn't answer when it was "
    "asked. Wingman is looking it up; try again in a minute."
)
PR_MERGED = (
    "The draft's pull request was merged on GitHub just now, so nothing was saved: Wingman is "
    "making it live. Open the file again in a moment; your edit then starts a new draft."
)
PR_CONFLICTS = (
    "The pull request conflicts with the base branch outside the knowledge files, so nothing "
    "was saved. Resolve it on GitHub, then save again."
)
CHANGE_UNKNOWN = (
    "GitHub didn't answer in time, so it isn't known whether the change reached its pull "
    "request. Run it again: Wingman reads the pull request first."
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
class PullView:
    """A knowledge pull request as the pages and API show it (BW-115)."""

    id: int
    kind: str
    branch: str
    title: str
    number: int | None
    url: str | None
    state: str
    head_commit: str | None
    merge_commit: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class PublishResult:
    ok: bool
    pull: PullView | None = None
    errors: list[str] = field(default_factory=list)
    # no_draft, draft_failing, conflict, pending, github; None when it went through.
    code: str | None = None
    created: bool = False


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
        base_branch: str = "main",
        labels: Sequence[str] = (),
        link: str = "",
    ):
        self._holder = holder
        self._sessions = sessions
        self._writer = writer
        self.branch = branch
        self._folder = folder
        self._author = author
        self._base_branch = base_branch
        self._labels = [label for label in labels if label]
        self._link = link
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

    def pull(self) -> PullView | None:
        """The draft's pull request: the open (or opening) one, else the newest one opened for
        this draft (a PR closed without merging still shows). None with no draft."""
        with self._sessions() as session:
            row = _row(session)
            if row is None:
                return None
            pull = (
                _open_pull(session, row.branch)
                or session.scalars(
                    select(KnowledgePull)
                    .where(
                        KnowledgePull.kind == "draft",
                        KnowledgePull.branch == row.branch,
                        # The branch name is reused by every draft: only this draft's PRs.
                        KnowledgePull.created_at >= row.created_at,
                    )
                    .order_by(KnowledgePull.id.desc())
                    .limit(1)
                ).first()
            )
            return _pull_view(pull) if pull is not None else None

    def last_published(self) -> PullView | None:
        """The newest merged draft PR, for the page once its draft is gone."""
        with self._sessions() as session:
            pull = session.scalars(
                select(KnowledgePull)
                .where(KnowledgePull.kind == "draft", KnowledgePull.state == "merged")
                .order_by(KnowledgePull.updated_at.desc(), KnowledgePull.id.desc())
                .limit(1)
            ).first()
            return _pull_view(pull) if pull is not None else None

    # -- changing --------------------------------------------------------------------------------

    def save(self, name: str, content: bytes, opened: str) -> DraftResult:
        """Put `content` as `name` into the draft, if the draft set with it passes the checks."""
        from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED, OFFERINGS_FROM_API

        if name not in FILES:
            return self._refused([f"{name!r} is not one of the knowledge files"])
        self._finish_merged()
        with self._lock:
            base, live = self._holder.live_snapshot()
            if base is None:
                return self._refused([NOT_SYNCED])
            self._take_reviews(live)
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
        self._finish_merged()
        with self._lock:
            base, live = self._holder.live_snapshot()
            if base is None:
                return self._refused([NOT_SYNCED])
            self._take_reviews(live)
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

    def publish(self, title: str | None = None) -> PublishResult:
        """Open a pull request from the draft branch into the base (BW-115).

        Syncs first, so a draft whose base moved is rebased onto it (`reconcile`); refused with
        no draft, one that fails its checks or conflicts, or one that couldn't be rebased. The
        PR row is reserved before GitHub is asked: on an unknown outcome it stays `opening` and
        `follow()` looks the PR up by branch; only a sure failure removes it. A draft that already
        has an open PR answers with it (further saves update that PR)."""
        result = self._holder.sync()
        with self._lock:
            with self._sessions() as session:
                row = _row(session)
                if row is None:
                    return PublishResult(ok=False, errors=[NO_DRAFT], code="no_draft")
                existing = _open_pull(session, row.branch)
                if existing is not None:
                    if existing.state == "opening":
                        return PublishResult(
                            ok=False,
                            pull=_pull_view(existing),
                            errors=[PUBLISH_PENDING],
                            code="pending",
                        )
                    return PublishResult(ok=True, pull=_pull_view(existing))
                # The row's problems are from its last write: with offerings_url the draft can
                # stop passing with no commit at all (the API dropped an offering), or pass
                # again (the API is back). Check it now, either way.
                _, live = self._holder.live_snapshot()
                try:
                    problems = self._holder.check_set(_overlay(live, row.files)) and []
                except KnowledgeError as exc:
                    problems = list(exc.errors)
                if problems != list(row.problems):
                    row.problems = problems
                    row.updated_at = utcnow()
                    session.commit()
                if row.problems:
                    return PublishResult(ok=False, errors=list(row.problems), code="draft_failing")
                if row.state == "conflict":
                    names = ", ".join(row.conflicts)
                    return PublishResult(
                        ok=False,
                        errors=[
                            f"The draft conflicts with the base over {names}: save those "
                            "files again first."
                        ],
                        code="conflict",
                    )
                base, _ = self._holder.live_snapshot()
                if not result.ok or row.base_commit != base:
                    return PublishResult(
                        ok=False, errors=[NOT_REBASED, *result.errors], code="github"
                    )
                title = (title or "").strip()[:200] or _default_title(row.changed)
                body = self._body(row)
                now = utcnow()
                pull = KnowledgePull(
                    kind="draft",
                    branch=row.branch,
                    title=title,
                    state="opening",
                    head_commit=row.head_commit,
                    created_at=now,
                    updated_at=now,
                )
                session.add(pull)
                session.commit()
                pull_id, branch = pull.id, row.branch
            try:
                opened = self._writer.create_pull(branch, self._base_branch, title, body)
            except GitHubUnreachable as exc:
                log.warning("knowledge draft PR: %s", exc)
                return PublishResult(ok=False, errors=[PUBLISH_UNKNOWN], code="github")
            except GitHubError as exc:
                log.warning("knowledge draft not published: %s", exc)
                with self._sessions() as session:
                    stored = session.get(KnowledgePull, pull_id)
                    if stored is not None:
                        session.delete(stored)
                        session.commit()
                return PublishResult(ok=False, errors=[str(exc)], code="github")
            with self._sessions() as session:
                stored = session.get(KnowledgePull, pull_id)
                _record_pull(stored, opened)
                session.commit()
                view = _pull_view(stored)
            try:
                self._writer.add_labels(opened.number, self._labels)
            except GitHubError as exc:
                log.warning("knowledge draft PR #%d not labelled: %s", opened.number, exc)
            log.info("knowledge draft published as PR #%d", opened.number)
            return PublishResult(ok=True, pull=view, created=True)

    def _finish_merged(self) -> None:
        """Before a save: if the draft's published PR has merged, finish it first (live, draft
        cleared, announced), so the save starts a new draft on the merged knowledge instead of
        landing on the published one. A GitHub failure leaves it to `_commit`'s own check."""
        with self._sessions() as session:
            row = _row(session)
            pull = _open_pull(session, row.branch) if row is not None else None
            if pull is None or pull.state != "open":
                return
            pull_id, number = pull.id, pull.number
        try:
            pr = self._writer.get_pull(number)
        except GitHubError as exc:
            log.warning("knowledge PR #%s not checked before a save: %s", number, exc)
            return
        if pr.state == "merged":
            self._merged(pull_id, pr)

    # -- Wingman's own changes (BW-116) ---------------------------------------------------------

    def read_for_change(
        self, kind: str, name: str, after: str | None = None
    ) -> tuple[bytes | None, str]:
        """`name` as a change of `kind` should start from: as it is on that kind's open PR
        branch (so a second run keeps what the first changed), else the live file. A PR that
        merged is finished first (it goes live, and the change starts a new PR). An open one is
        first brought up to date on GitHub with what went live since it opened (or with the
        newest head of the `after` PR it is built on), as GitHub's Update branch would, then
        read at its head, with any commit a reviewer pushed."""
        self.follow()
        try:
            return self._read_for_change(kind, name, after)
        except GitHubConflict as exc:
            raise GitHubConflict(_conflict_message(exc.args[0] if exc.args else "")) from None

    def _read_for_change(self, kind: str, name: str, after: str | None) -> tuple[bytes | None, str]:
        with self._lock:
            base, live = self._holder.live_snapshot()
            with self._sessions() as session:
                pull = _open_kind(session, kind)
                existing = _pull_view(pull) if pull is not None and pull.state == "open" else None
            head = None
            if existing is not None and base is not None:
                head = self._caught_up(existing, base, after)
            elif after is not None and base is not None:
                # A new PR will start from the PR it is built on, brought up to date.
                with self._sessions() as session:
                    needed = _open_kind(session, after)
                    needed = _pull_view(needed) if needed and needed.state == "open" else None
                if needed is not None:
                    head = self._caught_up(needed, base, None)
            if head is not None:
                content = self._writer.files_at(head, self._folder, [name]).get(name)
            else:
                content = live.get(name)
        return content, file_version(content)

    def _caught_up(self, pull: PullView, base: str, after: str | None) -> str | None:
        """The head of `pull`'s branch once it has what went live (`base`), or the newest head
        of the open `after` PR it is built on, which brings that too: merged on GitHub (its
        merges API, a real git merge of the whole repository) when the branch lacks it, so the
        PR's own changes, a reviewer's commits and every other file are kept. None when the
        PR is no longer open on GitHub. Raises `GitHubConflict` if the merge conflicts."""
        pr = self._writer.get_pull(pull.number)
        if pr.state != "open" or pr.head_commit is None:
            return None
        target = base
        if after is not None:
            with self._sessions() as session:
                needed = _open_kind(session, after)
                needed = _pull_view(needed) if needed and needed.state == "open" else None
            if needed is not None:
                # The PR it is built on, itself brought up to date with live first, so its
                # head brings both.
                dependency = self._caught_up(needed, base, None)
                if dependency is not None:
                    target = dependency
        head = pr.head_commit
        if self._writer.merge_base(target, head) != target:
            merged = self._writer.merge_into(
                pull.branch, target, f"Knowledge: bring {pull.branch} up to date"
            )
            head = merged or self._writer.get_pull(pull.number).head_commit or head
            log.info("knowledge change %s: PR #%s brought up to date", pull.kind, pull.number)
        with self._sessions() as session:
            stored = session.get(KnowledgePull, pull.id)
            if stored is not None and stored.head_commit != head:
                stored.head_commit = head
                stored.updated_at = utcnow()
                session.commit()
        return head

    def propose(
        self,
        kind: str,
        name: str,
        content: bytes,
        opened: str,
        title: str,
        why: str,
        after: str | None = None,
    ) -> PublishResult:
        """A change Wingman makes by itself (`kind`, e.g. "templates_refresh"), as its own pull
        request apart from the owner's draft: checked first (a failing check opens nothing),
        then committed on a branch `wingman/<kind>-<yyyymmdd-hhmm>-<n>` from the base and
        opened as a PR. While that kind's PR is open, a run commits on its branch instead (the
        PR updates), after bringing it up to date (`_caught_up`). `opened` is the
        `file_version` the caller started from, as `read_for_change` gave it: a stale one is
        refused. The PR row is reserved before GitHub is asked, as for publishing.

        `after`: a kind this change needs (the setup agent's path needs its template sources).
        While that kind's PR is open, a new branch starts from its head, an open one takes in
        its newest head, and the checks see its files, so this PR carries both and merging it
        alone never breaks the live knowledge."""
        from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED

        if name not in FILES:
            return PublishResult(ok=False, errors=[f"{name!r} is not one of the knowledge files"])
        with self._lock:
            base, live = self._holder.live_snapshot()
            if base is None:
                return PublishResult(ok=False, errors=[NOT_SYNCED], code="github")
            with self._sessions() as session:
                pull = _open_kind(session, kind)
                if pull is not None and pull.state == "opening":
                    return PublishResult(
                        ok=False, pull=_pull_view(pull), errors=[PUBLISH_PENDING], code="pending"
                    )
                existing = _pull_view(pull) if pull is not None else None
                needed = _open_kind(session, after) if after is not None else None
                needed = _pull_view(needed) if needed and needed.state == "open" else None
            others = {n: c for n, c in live.items() if n not in FILES}
            overlay, start_from, built_on = dict(live), base, None
            try:
                if existing is not None:
                    # GitHub's word, not the row's: the PR may have merged (its branch then
                    # takes no more commits) or taken a reviewer's commit.
                    head = self._caught_up(existing, base, after)
                    if head is None:
                        # Merged (or closed) on GitHub but not yet followed: a merge that
                        # doesn't pass the checks stays not live, and says so here.
                        if self._writer.get_pull(existing.number).state == "merged":
                            return PublishResult(
                                ok=False,
                                errors=[
                                    f"PR #{existing.number} has merged but isn't live yet: it "
                                    "goes live at the next sync if its knowledge passes the "
                                    "checks. Try again once it is."
                                ],
                                code="changed",
                            )
                        return PublishResult(
                            ok=False, errors=[CHANGED_SINCE_OPENED], code="changed"
                        )
                    existing = replace(existing, head_commit=head)
                    overlay = {**others, **self._writer.files_at(head, self._folder, FILES)}
                elif needed is not None:
                    # Started from the PR it is built on, brought up to date with live first
                    # (as the read was), so the checks see what merging this PR would bring.
                    dependency = self._caught_up(needed, base, None)
                    if dependency is not None:
                        start_from, built_on = dependency, needed
                        files = self._writer.files_at(start_from, self._folder, FILES)
                        overlay = {**others, **files}
            except GitHubConflict as exc:
                stuck = existing if existing is not None else needed
                return PublishResult(
                    ok=False, pull=stuck, errors=[_conflict_message(str(exc))], code="conflict"
                )
            except GitHubError as exc:
                return PublishResult(ok=False, errors=[str(exc)], code="github")
            start = overlay.get(name)
            if file_version(start) != opened:
                return PublishResult(ok=False, errors=[CHANGED_SINCE_OPENED], code="changed")
            if start == content:
                return PublishResult(ok=True, pull=existing)
            try:
                self._holder.check_set({**overlay, name: content})
            except KnowledgeError as exc:
                return PublishResult(ok=False, errors=exc.errors)
            message = f"Knowledge: {title}"
            if existing is not None:
                return self._update_change(existing, name, content, message)
            if built_on is not None:
                why += (
                    f"\n\nBuilt on PR #{built_on.number} ({built_on.title}), which it needs: "
                    "merging this one brings both."
                )
            return self._open_change(kind, start_from, name, content, title, why, message)

    def _update_change(
        self, pull: PullView, name: str, content: bytes, message: str
    ) -> PublishResult:
        """Commit `content` as `name` on the PR's branch, at its head."""
        from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED

        try:
            head = self._writer.commit_files(
                pull.head_commit, self._folder, {name: content}, message, self._author
            )
            # A fast-forward only: a commit pushed meanwhile, or a branch deleted on merge,
            # refuses the update instead of being overwritten or recreated.
            self._writer.advance_branch(pull.branch, head)
            # GitHub keeps a merged PR's branch unless told otherwise, so the fast-forward can
            # land on a PR that merged while this was written: then the commit is in nothing.
            after = self._writer.get_pull(pull.number)
            if after.state != "open" and not (
                after.state == "merged" and after.head_commit == head
            ):
                log.warning("knowledge change %s: PR #%s closed meanwhile", pull.kind, pull.number)
                return PublishResult(ok=False, errors=[CHANGED_SINCE_OPENED], code="changed")
        except GitHubUnreachable as exc:
            log.warning("knowledge change not committed: %s", exc)
            return PublishResult(ok=False, errors=[CHANGE_UNKNOWN, str(exc)], code="github")
        except GitHubRejected as exc:
            log.warning("knowledge change %s: branch moved, not committed: %s", pull.kind, exc)
            return PublishResult(ok=False, errors=[CHANGED_SINCE_OPENED], code="changed")
        except GitHubError as exc:
            log.warning("knowledge change not committed: %s", exc)
            return PublishResult(ok=False, errors=[str(exc)], code="github")
        with self._sessions() as session:
            stored = session.get(KnowledgePull, pull.id)
            stored.head_commit = head
            stored.updated_at = utcnow()
            session.commit()
            view = _pull_view(stored)
        log.info("knowledge change %s: PR #%s updated (%s)", pull.kind, pull.number, head[:7])
        return PublishResult(ok=True, pull=view)

    def _open_change(
        self, kind: str, base: str, name: str, content: bytes, title: str, why: str, message: str
    ) -> PublishResult:
        now = utcnow()
        stamp = f"wingman/{kind}-{now:%Y%m%d-%H%M}"
        with self._sessions() as session:
            stored = KnowledgePull(
                kind=kind,
                branch=stamp,
                title=title[:200],
                state="opening",
                created_at=now,
                updated_at=now,
            )
            session.add(stored)
            session.flush()
            # The row's id keeps it unique: two changes in one minute, or a new PR after one
            # merged, never share a branch (follow() finds a PR by its branch).
            branch = stored.branch = f"{stamp}-{stored.id}"
            session.commit()
            pull_id = stored.id
        body = "\n".join(
            [
                why,
                "",
                f"Changed: `{name}`",
                "Checks: passed",
                *([f"Wingman: {self._link.rstrip('/')}/knowledge"] if self._link else []),
            ]
        )
        try:
            head = self._writer.commit_files(
                base, self._folder, {name: content}, message, self._author
            )
            self._writer.set_branch(branch, head)
            with self._sessions() as session:
                session.get(KnowledgePull, pull_id).head_commit = head
                session.commit()
            opened = self._writer.create_pull(branch, self._base_branch, title[:200], body)
        except GitHubUnreachable as exc:
            # Kept as `opening`: follow() looks the PR up by branch, or frees the row.
            log.warning("knowledge change %s: %s", kind, exc)
            return PublishResult(ok=False, errors=[PUBLISH_UNKNOWN], code="github")
        except GitHubError as exc:
            log.warning("knowledge change %s not opened: %s", kind, exc)
            with self._sessions() as session:
                stale = session.get(KnowledgePull, pull_id)
                if stale is not None:
                    session.delete(stale)
                    session.commit()
            return PublishResult(ok=False, errors=[str(exc)], code="github")
        with self._sessions() as session:
            stored = session.get(KnowledgePull, pull_id)
            _record_pull(stored, opened)
            session.commit()
            view = _pull_view(stored)
        try:
            self._writer.add_labels(opened.number, self._labels)
        except GitHubError as exc:
            log.warning("knowledge PR #%d not labelled: %s", opened.number, exc)
        log.info("knowledge change %s opened as PR #%d", kind, opened.number)
        return PublishResult(ok=True, pull=view, created=True)

    def changes(self) -> list[PullView]:
        """Wingman's own PRs (not the draft's) that are open or opening, then the newest
        others, for the Knowledge page's list."""
        with self._sessions() as session:
            rows = session.scalars(
                select(KnowledgePull)
                .where(KnowledgePull.kind != "draft")
                .order_by(KnowledgePull.id.desc())
                .limit(20)
            ).all()
            views = [_pull_view(r) for r in rows]
        live = [v for v in views if v.state in ("opening", "open")]
        return live + [v for v in views if v.state not in ("opening", "open")][:5]

    def follow(self) -> None:
        """Check every open (or opening) pull request on GitHub: record its number once found,
        and what became of it. Called after each sync (and soon after GitHub's webhook says a PR
        changed). A merge syncs the base, clears the draft and sends `knowledge.published`, in
        the same commit as the PR row's change, so a retry after a stop still sends it. Never
        raises."""
        try:
            with self._sessions() as session:
                ids = list(
                    session.scalars(
                        select(KnowledgePull.id)
                        .where(KnowledgePull.state.in_(("opening", "open")))
                        .order_by(KnowledgePull.id)
                    )
                )
            for pull_id in ids:
                with self._lock:
                    merged = self._check_pull(pull_id)
                if merged is not None:
                    self._merged(pull_id, merged)
        except Exception as error:
            log.error("knowledge pull requests not checked: %s", type(error).__name__)

    def reconcile(self) -> None:
        """After a sync: rebase the draft onto the live base commit, if it moved. Never raises."""
        try:
            with self._lock:
                self._reconcile()
        except Exception as error:
            log.error("knowledge draft not rebased: %s", type(error).__name__)

    # -- inside the lock -------------------------------------------------------------------------

    def _body(self, row: KnowledgeDraft) -> str:
        lines = ["Knowledge changes made in Wingman.", "", "Changed files:"]
        lines += [f"- `{name}`" for name in row.changed]
        lines += ["", "Checks: passed", f"Version: `{row.version}`"]
        if self._link:
            lines.append(f"Wingman: {self._link.rstrip('/')}/knowledge")
        return "\n".join(lines)

    def _onto_base(
        self,
        row: KnowledgeDraft,
        base: str,
        live: Mapping[str, bytes],
        files: Mapping[str, str | None],
        conflicted: Sequence[str],
        changes: Mapping[str, bytes | None],
        message: str,
    ) -> str:
        """A save on a published draft whose base moved: the new head, built on the PR's head
        with the base merged in by GitHub, then this save. Every file the draft holds (an
        earlier save may have resolved one while another still conflicted, leaving the branch on
        the old base) first takes the base's text, so GitHub's merge is clean; the draft's text
        then goes back on top. Done on a scratch branch, so the PR's branch moves once, by
        fast-forward (the caller's). Raises `GitHubConflict` if the merge still conflicts."""
        draft_set = _overlay(live, files)
        names = [n for n in FILES if n in files or n in conflicted or n in changes]
        start = row.head_commit
        if names:
            start = self._writer.commit_files(
                start,
                self._folder,
                {n: live.get(n) for n in names},
                "Knowledge: take the base's " + ", ".join(names) + " before resolving",
                self._author,
            )
        scratch = f"wingman/merge-{start[:12]}"
        self._writer.set_branch(scratch, start)
        try:
            merged = self._writer.merge_into(
                scratch, base, f"Knowledge: bring {row.branch} up to date"
            )
            return self._writer.commit_files(
                merged or start,
                self._folder,
                {n: draft_set.get(n) for n in names},
                message,
                self._author,
            )
        finally:
            try:
                self._writer.delete_branch(scratch)
            except GitHubError as exc:
                log.warning("knowledge draft: scratch branch %s not deleted: %s", scratch, exc)

    def _is_published(self, branch: str) -> bool:
        """Whether `branch` has an open (or opening) pull request: others may push to it."""
        with self._sessions() as session:
            return _open_pull(session, branch) is not None

    def _take_reviews(self, live: Mapping[str, bytes], pr: PullRequest | None = None) -> None:
        """When the draft is published, take in what was pushed to its PR branch since
        Wingman's last commit there (a reviewer's fix, an "Update branch"): those files become
        the draft's, and its head the PR's, so the next save builds on them. GitHub out of
        reach changes nothing: a save then moves the branch by fast-forward only, which a
        branch that moved refuses."""
        with self._sessions() as session:
            row = _row(session)
            if row is None:
                return
            pull = _open_pull(session, row.branch)
            if pull is None or pull.state != "open" or pull.number is None:
                return
            number, known, at_base = pull.number, row.head_commit, row.base_commit
        try:
            pr = pr if pr is not None else self._writer.get_pull(number)
            if pr.state != "open" or pr.head_commit in (None, known):
                return
            theirs = self._writer.files_at(pr.head_commit, self._folder, FILES)
            ours = self._writer.files_at(known, self._folder, FILES)
            touched = [n for n in FILES if theirs.get(n) != ours.get(n)]
            before = self._writer.files_at(at_base, self._folder, FILES) if touched else {}
        except GitHubError as exc:
            log.warning("knowledge draft PR #%s not read: %s", number, exc)
            return
        with self._sessions() as session:
            row = _row(session)
            if row is None or row.head_commit != known:
                return
            files, bases = dict(row.files), dict(row.bases)
            for name in touched:
                files[name] = _text(theirs.get(name))
                bases.setdefault(name, file_version(before.get(name)))
            files, bases, conflicts = _settle(files, bases, live)
            try:
                version, problems = self._holder.check_set(_overlay(live, files)).version, []
            except KnowledgeError as exc:
                version, problems = None, exc.errors
            now = utcnow()
            row.head_commit = pr.head_commit
            if touched:
                row.files, row.bases, row.conflicts = files, bases, conflicts
                row.changed = [n for n in FILES if n in files and _bytes(files[n]) != live.get(n)]
                row.version, row.problems = version, problems
                row.state = "conflict" if conflicts else "open"
                row.updated_at = now
                session.flush()
                _announce(session, row.changed, version, problems, row.state, now)
            session.commit()
        log.info("knowledge draft: PR #%s commits taken in (%s)", number, pr.head_commit[:7])

    def _published_merged(self, branch: str) -> bool:
        """Whether `branch`'s open PR has merged on GitHub (or can't be checked: unsafe)."""
        with self._sessions() as session:
            pull = _open_pull(session, branch)
            if pull is None:
                return False
            if pull.state == "opening":
                return False
            number = pull.number
        try:
            return self._writer.get_pull(number).state == "merged"
        except GitHubError as exc:
            log.warning("knowledge PR #%s not checked before a save: %s", number, exc)
            return False

    def _check_pull(self, pull_id: int) -> PullRequest | None:
        """Bring one PR row up to date with GitHub. Returns GitHub's PR when it has merged and
        the row isn't marked yet (the caller finishes it outside the lock); None otherwise."""
        with self._sessions() as session:
            stored = session.get(KnowledgePull, pull_id)
            if stored is None or stored.state not in ("opening", "open"):
                return None
            if stored.state == "opening":
                try:
                    found = self._writer.find_pull(stored.branch)
                except GitHubError as exc:
                    log.warning("knowledge PR not looked up: %s", exc)
                    return None
                known = set(
                    session.scalars(
                        select(KnowledgePull.number).where(KnowledgePull.number.is_not(None))
                    )
                )
                if found is None or found.number in known:
                    # GitHub has no PR for it: the create never happened. Free the draft to
                    # be published again.
                    session.delete(stored)
                    session.commit()
                    log.info(
                        "knowledge PR for %s was never opened; reservation freed", stored.branch
                    )
                    return None
                pr = found
            else:
                try:
                    pr = self._writer.get_pull(stored.number)
                except GitHubError as exc:
                    log.warning("knowledge PR #%s not checked: %s", stored.number, exc)
                    return None
            if pr.state == "merged":
                if stored.state == "opening":
                    _record_pull(stored, pr, state="open")
                    session.commit()
                return pr
            if (stored.number, stored.state, stored.head_commit) != (
                pr.number,
                pr.state,
                pr.head_commit,
            ):
                _record_pull(stored, pr)
                session.commit()
                if pr.state == "closed":
                    log.info("knowledge PR #%d closed without merging; the draft stays", pr.number)
            return None

    def _merged(self, pull_id: int, pr: PullRequest) -> None:
        """A PR merged on GitHub: make the base live, then mark the row, clear the draft it
        published and announce it, in one commit. A failed sync leaves the row open, to retry."""
        from wingman_leads.core import events  # core imports knowledge

        result = self._holder.sync()
        if not result.ok:
            log.warning("merged knowledge PR #%d not live yet: %s", pr.number, result.errors)
            return
        with self._lock:
            with self._sessions() as session:
                stored = session.get(KnowledgePull, pull_id)
                if stored is None or stored.state != "open":
                    return
                now = utcnow()
                _record_pull(stored, pr, state="merged")
                stored.updated_at = now
                kept = False
                row = _row(session)
                if row is not None and row.branch == stored.branch and stored.kind == "draft":
                    if row.head_commit != pr.head_commit and pr.head_commit is not None:
                        # Kept only for what Wingman saved after the merge: the draft head's
                        # files against the newest commit it shares with the merged head, so a
                        # reviewer's commit on the PR branch isn't read as an edit to undo, and
                        # every file counts (a file saved back to its old live text drops out of
                        # the draft's own list). A save after a squash merge went live is built
                        # on the merge commit, so the shared commit is the old base.
                        try:
                            shared = self._writer.merge_base(pr.head_commit, row.head_commit)
                            saved = self._writer.files_at(row.head_commit, self._folder, FILES)
                            before = self._writer.files_at(shared, self._folder, FILES)
                            merged = self._writer.files_at(pr.head_commit, self._folder, FILES)
                        except GitHubError as exc:
                            log.warning("merged knowledge PR #%d not finished: %s", pr.number, exc)
                            return
                        differ = [
                            n
                            for n in FILES
                            if saved.get(n) != before.get(n) and saved.get(n) != merged.get(n)
                        ]
                        kept = bool(differ)
                        if kept:
                            # The draft is now those saves on top of what was merged; the
                            # reconcile below rebuilds it on the live base (the base commit set
                            # to the merged head makes it run even when the sync already went).
                            row.files = {n: _text(saved.get(n)) for n in differ}
                            row.bases = {n: file_version(merged.get(n)) for n in differ}
                            row.base_commit = pr.head_commit
                    if not kept:
                        session.delete(row)
                events.emit_global(
                    session,
                    "knowledge.published",
                    {
                        "pr": pr.number,
                        "url": pr.url,
                        "kind": stored.kind,
                        "commit": pr.merge_commit,
                        "version": self._holder.current.version,
                    },
                    now,
                )
                session.commit()
            if kept:
                self._reconcile()
        log.info("knowledge PR #%d merged and live", pr.number)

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
        from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED

        if row is not None and self._published_merged(row.branch):
            # It merged after `_finish_merged` looked: refuse rather than add to what merged.
            return self._refused([PR_MERGED], code="pr_merged")
        files = dict(row.files) if row is not None else {}
        bases = dict(row.bases) if row is not None else {}
        # What conflicted before this save: a published draft resolving them takes the base in.
        conflicted = _settle(files, bases, live)[2]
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

        published = row is not None and self._is_published(row.branch)
        on_base = row is None or row.base_commit == base
        through_base = published and not on_base and not conflicts
        if published:
            # Others may push to a PR's branch: build on its head and move it by fast-forward
            # only. A new base comes in by a merge on GitHub, never a rebuild.
            parent = row.head_commit
            commit_changes = changes
            if not through_base:
                base = row.base_commit
        elif on_base:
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
            if through_base:
                head = self._onto_base(row, base, live, files, conflicted, changes, message)
            else:
                head = self._writer.commit_files(
                    parent, self._folder, commit_changes, message, self._author
                )
            if published:
                self._writer.advance_branch(row.branch, head)
            else:
                # An existing draft keeps its own branch, even if KNOWLEDGE_DRAFT_BRANCH changed.
                self._writer.set_branch(row.branch if row is not None else self.branch, head)
        except GitHubUnreachable as exc:
            log.warning("knowledge draft: %s", exc)
            return self._refused([UNKNOWN_OUTCOME, str(exc)], code="github")
        except GitHubConflict as exc:
            # Only a file outside the knowledge files can still conflict (each of those was
            # reset to the base's text first): that is for GitHub's own conflict editor.
            log.warning("knowledge draft: the PR conflicts with the base, not saved: %s", exc)
            return self._refused([PR_CONFLICTS], code="conflict")
        except GitHubRejected as exc:
            # Someone pushed to the PR's branch meanwhile: nothing of theirs is overwritten.
            log.warning("knowledge draft: the PR branch moved, not saved: %s", exc)
            return self._refused([CHANGED_SINCE_OPENED], code="changed")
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
            pull = _open_pull(session, row.branch)
            published = pull is not None and pull.state == "open"
            if published:
                # The base may have moved because this very PR merged: leave the draft to
                # follow(), which clears it, rather than rebase what was just published.
                try:
                    pr = self._writer.get_pull(pull.number)
                except GitHubError as exc:
                    log.warning("knowledge draft not rebased: %s", exc)
                    return
                if pr.state == "merged":
                    return
        if published:
            self._take_reviews(live, pr)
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
        if not conflicts and published:
            # Others may have pushed to the PR's branch: bring the base in with a real merge
            # on GitHub, which keeps every commit on it.
            try:
                merged = self._writer.merge_into(
                    row.branch, base, f"Knowledge: bring {row.branch} up to date"
                )
                head = merged or self._writer.get_pull(pr.number).head_commit or head
            except GitHubConflict as exc:
                log.warning("knowledge draft PR conflicts with the new base: %s", exc)
                return
            except GitHubError as exc:
                log.warning("knowledge draft not brought up to date: %s", exc)
                return
            new_base = base
        elif not conflicts:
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
                now = utcnow()
                # Deleting the branch closes its PR on GitHub: retire the row with the draft,
                # so the next draft on the same branch opens a PR of its own.
                for pull in session.scalars(
                    select(KnowledgePull).where(
                        KnowledgePull.kind == "draft",
                        KnowledgePull.branch == stored.branch,
                        KnowledgePull.state.in_(("opening", "open")),
                    )
                ):
                    pull.state, pull.updated_at = "closed", now
                session.delete(stored)
                _announce(session, [], None, [], "discarded", now)
                session.commit()
        log.info(why)
        return DraftResult(ok=True, version=self._holder.current.version)

    def _refused(self, errors: list[str], code: str | None = None) -> DraftResult:
        return DraftResult(ok=False, version=self._holder.current.version, errors=errors, code=code)


def _conflict_message(what: str) -> str:
    """What to do about a Wingman PR GitHub can't bring up to date (`what`: GitHub's words,
    naming the branch)."""
    if what.startswith("A pull request of Wingman's"):
        return what
    return (
        f"A pull request of Wingman's can't take in what changed since it was opened ({what}). "
        "Merge or close it on GitHub, then try again."
    )


def _open_kind(session: Session, kind: str) -> KnowledgePull | None:
    return session.scalars(
        select(KnowledgePull)
        .where(KnowledgePull.kind == kind, KnowledgePull.state.in_(("opening", "open")))
        .order_by(KnowledgePull.id.desc())
        .limit(1)
    ).first()


def _open_pull(session: Session, branch: str) -> KnowledgePull | None:
    return session.scalars(
        select(KnowledgePull)
        .where(KnowledgePull.branch == branch, KnowledgePull.state.in_(("opening", "open")))
        .order_by(KnowledgePull.id.desc())
        .limit(1)
    ).first()


def _record_pull(stored: KnowledgePull, pr: PullRequest, state: str | None = None) -> None:
    stored.number = pr.number
    stored.url = pr.url
    stored.state = state or pr.state
    stored.head_commit = pr.head_commit or stored.head_commit
    stored.merge_commit = pr.merge_commit
    stored.updated_at = utcnow()


def _pull_view(pull: KnowledgePull) -> PullView:
    return PullView(
        id=pull.id,
        kind=pull.kind,
        branch=pull.branch,
        title=pull.title,
        number=pull.number,
        url=pull.url,
        state=pull.state,
        head_commit=pull.head_commit,
        merge_commit=pull.merge_commit,
        created_at=pull.created_at,
        updated_at=pull.updated_at,
    )


def _default_title(changed: Sequence[str]) -> str:
    title = "Knowledge: " + ", ".join(changed)
    return title if len(title) <= 200 else title[:197] + "..."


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
