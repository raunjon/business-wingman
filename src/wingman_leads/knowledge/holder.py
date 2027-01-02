"""The live knowledge a running Wingman uses, reloadable without a restart.

A reload replaces the live version only when the new files both load and pass
``check_knowledge``. A broken edit is reported and the last good version keeps
serving, so a typo can never take the assistant down.

When settings.yaml sets ``offerings_url``, the offerings are fetched from it on start, on
every reload and on every ``refresh()`` (which a background thread calls). The same rule
holds: a fetch that fails, or returns offerings that fail a check, leaves the live version
alone and is reported. A refresh refetches only the offerings; the files stay those of the
live version, so a half-finished edit on disk never goes live without Reload. Each accepted
response is saved, and a start with the API down uses that saved copy.

``save()`` is the dashboard editor's way in (BW-58): one edited file, combined with the other
files of the live version, passes the same checks before it is written to disk; only then is it
written (through a temp file and a rename) and made live. A failed check or write changes nothing.

``restore()`` (BW-59) puts back the files of a kept version the same way: checked first (with the
offerings fetched again, if they come from an API), written only if they pass. With
``keep_versions()``, each set of files that goes live (at start, and from a save, a Reload or a
restore) is handed to the version log; an offerings refresh is not a new version of the files.

With a repo set (BW-111), the folder follows a GitHub repo's base branch: ``sync()`` reads the
branch's newest commit through the GitHub API (outside the lock), checks it the same way and, if
it passes, writes it to the folder and makes it live, kept as a ``sync`` version with its commit.
It runs at start (a GitHub failure then starts on the folder as it is), on Reload and from a
background thread. In repo mode the knowledge is changed in the repo, so ``save()`` and
``restore()`` are refused.

With a ``SentOfferingsStore`` (BW-130), offerings the business's own system sent over the API
replace the folder's: ``put_offerings()`` checks a list with the live files and, if it passes,
keeps it in the database and makes it live (a new knowledge version, no new version of the
files); ``clear_offerings()`` goes back to the folder's. While a list is kept, offerings_url is
never fetched, offerings.yaml can't be edited, and every reload, save, restore and sync is checked
with it. It is read at start, so a restart starts with it without calling anything.

Readers take ``holder.current`` once and use that object for the whole draft. The
swap is a single reference assignment and ``Knowledge`` objects are not changed
after loading, so a draft in progress keeps one consistent version even if a reload
lands halfway through.
"""

import logging
import os
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from wingman_leads.knowledge.check import check_knowledge
from wingman_leads.knowledge.github import GitHubError
from wingman_leads.knowledge.loader import (
    FILES,
    OFFERINGS_API,
    OFFERINGS_FILE,
    FolderFiles,
    build_knowledge,
    file_version,
    offerings_url,
    read_folder,
    settings_of,
)
from wingman_leads.knowledge.models import Knowledge, KnowledgeError
from wingman_leads.knowledge.offerings_api import OfferingsApi, OfferingsFetchError
from wingman_leads.knowledge.sent_offerings import Sent, SentOfferingsStore, canonical

log = logging.getLogger(__name__)

CHANGED_SINCE_OPENED = (
    "This file changed since you opened it, so your edit was not saved. "
    "Copy your changes, open the file again and reapply them."
)
OFFERINGS_FROM_API = (
    f"{OFFERINGS_FILE}: the offerings come from offerings_url in settings.yaml, "
    "so they are changed there, not here"
)

OFFERINGS_SENT = (
    f"{OFFERINGS_FILE}: your system sends the offerings to Wingman over the API, and those "
    "replace this file, so they are changed there, not here"
)
SENT_NOT_KEPT = "the offerings could not be kept in the database, so nothing changed"

CHANGED_ON_DISK = (
    "A knowledge file was changed in the folder since the live version was loaded, so nothing "
    "was restored. Reload it on the Settings page, or undo that change, and restore again."
)


RETIRED = (
    "The knowledge's settings were changed while this ran, so nothing was changed. Try again; "
    "it then uses the new settings."
)


def from_repo_message(repo: str) -> str:
    """Why a save or restore is refused while the knowledge follows a repo."""
    return f"knowledge comes from {repo}; change it there"


class _ChangedOnDisk(Exception):
    """A file was changed on disk while a dashboard save or restore was being checked."""

    def __init__(self, message: str = CHANGED_SINCE_OPENED):
        super().__init__(message)
        self.message = message


class VersionRecorder(Protocol):
    """Where the files of each version that goes live are kept (`versions.VersionLog`)."""

    def record(
        self, how, raw: Mapping[str, bytes], version: str, commit: str | None = None
    ) -> object: ...

    def went_live(self, how: str, version: str) -> None:
        """A new version went live with the same files: only the fetched offerings changed."""


@dataclass(frozen=True)
class ReloadResult:
    ok: bool
    version: str  # the live version after the reload: the new one, or the kept one
    errors: list[str] = field(default_factory=list)
    # Why it was refused, when that isn't the checks: "from_repo" (a save or restore while the
    # knowledge follows a repo) or "github" (GitHub couldn't be read).
    code: str | None = None
    # In repo mode, the pull request a change by Wingman itself opened or updated (BW-116):
    # a `drafts.PullView`. The live version is then unchanged until it is merged.
    pull: object | None = None


class RepoReader(Protocol):
    """What a sync needs from GitHub (`github.GitHubClient`)."""

    repo: str

    def head(self, branch: str) -> str: ...

    def files_at(self, commit: str, folder: str, names) -> dict[str, bytes]: ...


@dataclass(frozen=True)
class KnowledgeRepo:
    """Where the knowledge comes from in repo mode: a folder on a repo's base branch."""

    reader: RepoReader
    branch: str = "master"
    path: str = "knowledge"

    @property
    def name(self) -> str:
        return self.reader.repo


@dataclass(frozen=True)
class RepoStatus:
    """How the last sync went, for the Knowledge page and the API. Never holds the token."""

    repo: str
    branch: str
    path: str
    live_commit: str | None  # None: the folder went live without a sync (GitHub failed at start)
    checked_at: datetime | None  # the last time GitHub was asked
    synced_at: datetime | None  # the last time the live commit was confirmed as the head
    problems: list[str] = field(default_factory=list)  # empty when the last sync went well


@dataclass(frozen=True)
class OfferingsStatus:
    """How the last fetch from `offerings_url` went, for the Settings page."""

    url: str
    checked_at: datetime
    errors: list[str] = field(default_factory=list)  # empty when it was accepted
    # True when the live offerings are the saved copy, because the API failed on start.
    from_saved_copy: bool = False


def _checked(
    files: FolderFiles, offerings_json: bytes | None, sent: bytes | None = None
) -> Knowledge:
    knowledge = build_knowledge(files, offerings_json, sent=sent)
    problems = check_knowledge(knowledge)
    if problems:
        raise KnowledgeError(problems)
    return knowledge


class KnowledgeHolder:
    def __init__(
        self,
        folder: Path,
        offerings_api: OfferingsApi | None = None,
        repo: KnowledgeRepo | None = None,
        sent: SentOfferingsStore | None = None,
    ):
        self.folder = Path(folder)
        self._api = offerings_api if offerings_api is not None else OfferingsApi()
        self._lock = threading.Lock()
        # Syncs one at a time, so an older head fetched slowly never lands after a newer one.
        # GitHub is called under this lock, never under `_lock`.
        self._sync_lock = threading.Lock()
        self.offerings_status: OfferingsStatus | None = None
        self._versions: VersionRecorder | None = None
        self._repo = repo
        self._live_commit: str | None = None
        self.repo_status: RepoStatus | None = None
        self._start_how = "start"
        # Another holder took this one's place (BW-122): it changes nothing any more.
        self._retired = False
        self._drafts = None  # drafts.DraftStore, in repo mode once the app keeps drafts (BW-113)
        # Offerings sent over the API (BW-130), and where they are kept.
        self._sent_store = sent
        self._sent: Sent | None = sent.load() if sent is not None else None
        # Why kept offerings couldn't go live (at start, or when the app attached the store).
        self.sent_problems: list[str] = []
        if repo is None:
            self._current, self._files = self._start()
        else:
            self._current, self._files = self._start_from_repo(repo)

    @property
    def repo(self) -> KnowledgeRepo | None:
        return self._repo

    @property
    def live_commit(self) -> str | None:
        return self._live_commit

    def keep_versions(self, recorder: VersionRecorder, replaces: str | None = None) -> None:
        """From now on, hand each set of files that goes live to `recorder`, starting with the
        live one. `replaces`: the version that was live until this holder took over (its settings
        changed), so a new version with the same files is announced too."""
        with self._lock:
            self._versions = recorder
            kept = self._record(self._start_how, self._files, self._live_commit)
            if kept is None and replaces is not None and replaces != self._current.version:
                self._went_live("reload")

    @contextmanager
    def paused(self) -> Iterator[None]:
        """Nothing changes this holder's files, version or draft meanwhile: waits for a sync,
        save or draft operation in progress, and holds up the next. `current` still answers."""
        drafts = self._drafts.paused() if self._drafts is not None else nullcontext()
        # The order a sync takes them in.
        with self._sync_lock, drafts, self._lock:
            yield

    def retire(self) -> None:
        """For good, inside `paused()`: another holder has the workspace's files from now on.
        What is asked of this one later is refused."""
        self._retired = True

    @property
    def retired(self) -> bool:
        """Whether another holder took over. The draft store asks under its own lock, which
        `paused()` takes, so the answer holds until it lets go."""
        return self._retired

    def keep_drafts(self, store) -> None:
        """In repo mode, the dashboard's and API's edits go to `store` (a `drafts.DraftStore`)
        instead of being refused, and each sync rebases the draft onto the new base (BW-113)."""
        self._drafts = store
        store.reconcile()

    @property
    def drafts(self):
        return self._drafts

    @property
    def current(self) -> Knowledge:
        return self._current

    def keep_sent(self, store: SentOfferingsStore) -> None:
        """Keep sent offerings in `store` from now on. A holder built without a store also makes
        the ones it holds live, if they pass with the live files; one built with a store read
        them at start, and only changes where it writes."""
        with self._lock:
            had_store = self._sent_store is not None
            self._sent_store = store
            if had_store:
                return
            sent = store.load()
            if sent is None:
                return
            try:
                knowledge = _checked(self._files, None, sent=sent.body)
            except KnowledgeError as exc:
                self._sent_not_live(exc.errors)
                return
            self._sent = sent
            self._current = knowledge

    @property
    def keeps_sent(self) -> bool:
        """Whether offerings sent over the API can be kept (a store is attached)."""
        return self._sent_store is not None

    @property
    def offerings_sent(self) -> Sent | None:
        """The offerings the business's own system sent, while they replace the folder's."""
        return self._sent

    @property
    def offerings_source(self) -> str:
        """Where the live offerings come from: `api` (sent), `url` (offerings_url) or `file`."""
        if self._sent is not None:
            return "api"
        return "url" if self.offerings_url is not None else "file"

    def put_offerings(self, offerings: list) -> ReloadResult:
        """Make `offerings` (a JSON list, as offerings_url answers) the live offerings, if they
        pass the checks with the live files; kept in the database first. The same list again
        changes nothing but the time it was last sent."""
        if self._sent_store is None:
            raise RuntimeError("put_offerings() needs a SentOfferingsStore")
        body = canonical(offerings)
        with self._lock:
            if self._retired:
                return self._refused([RETIRED], code="retired")
            now = datetime.now(UTC)
            if self._sent is not None and self._sent.body == body:
                knowledge = self._current
            else:
                try:
                    knowledge = _checked(self._files, None, sent=body)
                except KnowledgeError as exc:
                    return self._refused(exc.errors)
            new_version = knowledge.version != self._current.version
            try:
                self._sent_store.save(body, now, knowledge.version if new_version else None)
            except Exception as error:
                log.error("sent offerings not kept: %s", type(error).__name__)
                return self._refused([SENT_NOT_KEPT])
            self._sent = Sent(body, now)
            self.sent_problems = []
            if new_version:
                self._current = knowledge
                log.info("offerings sent over the API: version %s is live", knowledge.version)
            return ReloadResult(ok=True, version=self._current.version)

    def clear_offerings(self) -> ReloadResult:
        """Forget the sent offerings: the folder's (offerings.yaml, or fetched from
        offerings_url) apply again, if they pass the checks; otherwise nothing changes."""
        if self._sent_store is None:
            raise RuntimeError("clear_offerings() needs a SentOfferingsStore")
        with self._lock:
            if self._retired:
                return self._refused([RETIRED], code="retired")
            if self._sent is None:
                # A list kept but not live (it didn't pass at start) is forgotten too, or a
                # restart with files it fits again would bring it back.
                try:
                    self._sent_store.clear(datetime.now(UTC), None)
                except Exception as error:
                    log.error("sent offerings not forgotten: %s", type(error).__name__)
                    return self._refused([SENT_NOT_KEPT])
                self.sent_problems = []
                return ReloadResult(ok=True, version=self._current.version)
            files = self._files
            url = offerings_url(files)
            body = None
            try:
                if url is not None:
                    body = self._api.fetch(url)
                knowledge = _checked(files, body)
            except (OfferingsFetchError, KnowledgeError) as exc:
                errors = exc.errors if isinstance(exc, KnowledgeError) else [str(exc)]
                return self._refused(errors, code="folder")
            new_version = knowledge.version != self._current.version
            try:
                self._sent_store.clear(
                    datetime.now(UTC), knowledge.version if new_version else None
                )
            except Exception as error:
                log.error("sent offerings not forgotten: %s", type(error).__name__)
                return self._refused([SENT_NOT_KEPT])
            self._sent = None
            self.sent_problems = []
            if url is not None:
                self._api.save(url, body)
                self._note(url, [])
            if new_version:
                self._current = knowledge
                log.info("sent offerings forgotten: version %s is live", knowledge.version)
            return ReloadResult(ok=True, version=self._current.version)

    def _fetch_url(self, files: FolderFiles) -> str | None:
        """The offerings_url to fetch for `files`: none while sent offerings replace them."""
        return None if self._sent is not None else offerings_url(files)

    def _build(self, files: FolderFiles, body: bytes | None) -> Knowledge:
        return _checked(files, body, sent=self._sent.body if self._sent is not None else None)

    def _sent_not_live(self, errors: list[str]) -> None:
        log.warning(
            "the offerings your system sent don't pass with the knowledge files, so the "
            "folder's are used until it sends them again: %s",
            "; ".join(errors),
        )
        self.sent_problems = list(errors)

    def live_snapshot(self) -> tuple[str | None, dict[str, bytes]]:
        """The live commit (repo mode) and the live files, read together."""
        with self._lock:
            # Without a base commit, a retired holder's draft store refuses to change anything.
            return None if self._retired else self._live_commit, dict(self._files.raw)

    def check_set(self, raw: Mapping[str, bytes]) -> Knowledge:
        """Check a whole set of knowledge files as a save would, fetching the offerings if
        settings.yaml sets offerings_url; raises `KnowledgeError`. Changes nothing."""
        files = self._repo_files(raw)
        url = self._fetch_url(files)
        body = None
        if url is not None:
            try:
                body = self._api.fetch(url)
            except OfferingsFetchError as exc:
                raise KnowledgeError([str(exc)]) from None
        return self._build(files, body)

    def edit(self, name: str, content: bytes, opened: str):
        """The owner's edit, from the dashboard or the API: saved live, or in repo mode into the
        draft (BW-113). Wingman's own writers call `save()`, which repo mode refuses."""
        if self._repo is not None and self._drafts is not None:
            return self._drafts.save(name, content, opened)
        return self.save(name, content, opened)

    def edit_restore(self, files: Mapping[str, str]):
        """The owner's restore of a kept version: live, or in repo mode into the draft."""
        if self._repo is not None and self._drafts is not None:
            return self._drafts.restore(files)
        return self.restore(files)

    @property
    def edit_offerings_url(self) -> str | None:
        """Where the offerings being edited come from: the draft's settings in repo mode (a
        restored draft may hold file-based offerings while live ones come from an API), the
        live ones otherwise."""
        if self._repo is not None and self._drafts is not None:
            return self._drafts.offerings_url()
        return self.offerings_url

    @property
    def edit_zone(self) -> ZoneInfo:
        """The timezone the files being edited use: the draft's settings in repo mode (a draft
        may change it), the live one otherwise or when the draft's settings don't parse."""
        if self._repo is not None and self._drafts is not None:
            settings = settings_of(self._drafts.draft_set())
            if settings is not None:
                return settings.zone
        return self._current.settings.zone

    def offerings_url_of(self, raw: Mapping[str, bytes]) -> str | None:
        """Where a set of knowledge files takes its offerings from (None: offerings.yaml)."""
        return offerings_url(self._repo_files(raw))

    def read_for_edit(self, name: str) -> tuple[bytes | None, str, bool]:
        """`name` as the editor opens it, its `file_version`, and whether it is the draft's."""
        if self._repo is not None and self._drafts is not None:
            if name not in FILES:
                raise ValueError(f"{name!r} is not a knowledge file")
            return self._drafts.read_file(name)
        content, revision = self.read_file(name)
        return content, revision, False

    def reload(self) -> ReloadResult:
        """Read the files again (and fetch the offerings, if they come from an API). In repo
        mode, sync from the repo instead."""
        if self._repo is not None:
            return self.sync()
        # The lock serialises reloads and refreshes, so a slow one of older content can never
        # swap in after a newer one. Readers never take it.
        with self._lock:
            if self._retired:
                return self._refused([RETIRED], code="retired")
            files = read_folder(self.folder)
            return self._try(files, self._fetch_url(files), how="reload")

    @property
    def live_files(self) -> dict[str, bytes]:
        """The files of the live version, as they were when it went live."""
        return dict(self._files.raw)

    @property
    def offerings_url(self) -> str | None:
        """Where the live version's offerings come from, or None when they are offerings.yaml."""
        return offerings_url(self._files)

    def read_file(self, name: str) -> tuple[bytes | None, str]:
        """One knowledge file as it is on disk now (None if missing), with its `file_version`."""
        if name not in FILES:
            raise ValueError(f"{name!r} is not a knowledge file")
        try:
            content = (self.folder / name).read_bytes()
        except FileNotFoundError:
            content = None
        return content, file_version(content)

    def save(self, name: str, content: bytes, opened: str) -> ReloadResult:
        """Make `content` the new `name`, if the folder with it passes the checks.

        `opened` is the `file_version` of the file the edit started from; if the file on disk
        has changed since, the save is refused so nobody's edit is silently overwritten."""
        if name not in FILES:
            return self._refused([f"{name!r} is not one of the knowledge files"])
        if self._repo is not None:
            return self._refused([from_repo_message(self._repo.name)], code="from_repo")
        with self._lock:
            if self._retired:
                return self._refused([RETIRED], code="retired")
            if name == OFFERINGS_FILE and self._sent is not None:
                return self._refused([OFFERINGS_SENT])
            if name == OFFERINGS_FILE and self.offerings_url is not None:
                return self._refused([OFFERINGS_FROM_API])
            try:
                on_disk = (self.folder / name).read_bytes()
            except FileNotFoundError:
                on_disk = None
            except OSError as exc:
                return self._refused([f"{name}: could not be read ({exc.strerror})"])
            if file_version(on_disk) != opened:
                return self._refused([CHANGED_SINCE_OPENED])

            live = self._files
            files = FolderFiles(
                folder=live.folder,
                raw={**live.raw, name: content},
                missing=tuple(m for m in live.missing if m != name),
            )
            before = self._current.version
            result = self._try(
                files,
                self._fetch_url(files),
                before_live=lambda: self._write({name: content}, {name: opened}),
                how="save",
            )
            if result.ok:
                log.info(
                    "%s saved from the dashboard: version %s -> %s", name, before, result.version
                )
            return result

    def read_change_file(
        self, kind: str, name: str, after: str | None = None
    ) -> tuple[bytes | None, str]:
        """`name` as a change Wingman makes by itself (`kind`) should start from: the live file,
        or in repo mode that kind's open pull request's version of it (BW-116). Raises
        `GitHubError` when GitHub can't say: the live file is no stand-in for an open PR (a
        change the live file already shows could be one the PR undoes)."""
        if self._repo is not None and self._drafts is not None:
            return self._drafts.read_for_change(kind, name, after)
        return self.read_file(name)

    def write_change(
        self,
        kind: str,
        name: str,
        content: bytes,
        opened: str,
        title: str,
        why: str,
        after: str | None = None,
    ) -> ReloadResult:
        """A change Wingman makes by itself (a templates refresh, the setup agent, a template
        submission). With a folder it is a save, live at once; in repo mode it opens (or
        updates) that kind's own pull request and goes live when that is merged (BW-116)."""
        if self._repo is None:
            return self.save(name, content, opened)
        if self._drafts is None:
            return self._refused([from_repo_message(self._repo.name)], code="from_repo")
        try:
            outcome = self._drafts.propose(kind, name, content, opened, title, why, after)
        except GitHubError as exc:
            return self._refused([str(exc)], code="github")
        if not outcome.ok:
            errors = outcome.errors
            return self._refused(errors, code=outcome.code if outcome.code != "changed" else None)
        return ReloadResult(ok=True, version=self._current.version, pull=outcome.pull)

    def _refused(self, errors: list[str], code: str | None = None) -> ReloadResult:
        return ReloadResult(ok=False, version=self._current.version, errors=errors, code=code)

    def restore(self, files: Mapping[str, str]) -> ReloadResult:
        """Make `files` (name -> text, a kept version's files) the folder's files again, if they
        pass the checks. A file the version didn't have is removed. Nothing is overwritten if a
        file it changes was edited on disk since the live version was loaded."""
        unknown = sorted(n for n in files if n not in FILES)
        if unknown:
            return self._refused([f"{n!r} is not one of the knowledge files" for n in unknown])
        if self._repo is not None:
            return self._refused([from_repo_message(self._repo.name)], code="from_repo")
        raw = {n: files[n].encode("utf-8") for n in FILES if n in files}
        with self._lock:
            if self._retired:
                return self._refused([RETIRED], code="retired")
            live = self._files
            changes = {n: raw.get(n) for n in FILES if raw.get(n) != live.raw.get(n)}
            if not changes:
                return ReloadResult(ok=True, version=self._current.version)
            opened = {n: file_version(live.raw.get(n)) for n in changes}
            restored = FolderFiles(
                folder=live.folder,
                raw=raw,
                missing=tuple(n for n in FILES if n not in raw),
            )
            before = self._current.version
            result = self._try(
                restored,
                self._fetch_url(restored),
                before_live=lambda: self._write(changes, opened, CHANGED_ON_DISK),
                how="restore",
            )
            if result.ok:
                log.info("knowledge restored: version %s -> %s", before, result.version)
            return result

    def _write(
        self,
        changes: Mapping[str, bytes | None],
        opened: Mapping[str, str],
        changed_message: str = CHANGED_SINCE_OPENED,
    ) -> None:
        """Write each changed file (None: remove it) through a temp file in the same folder,
        renamed over the file, so a reader sees the old file or the new one, never half of one.

        A file keeps its permission bits (mkstemp's 0600 would hide it from host-side tools); a
        new file gets 0644. The checks before this can take a while (an offerings fetch), and the
        lock doesn't cover edits made directly on disk, so each file's `opened` version is checked
        again after the temp files are written and before any rename: raises `_ChangedOnDisk` if
        someone changed one, and then nothing is renamed.

        If a rename or removal fails partway (a restore changes several files), the files already
        changed are put back as they were before raising, so the folder still matches the live
        version that stays live."""
        temps: dict[str, str] = {}
        originals: dict[str, tuple[bytes | None, int]] = {}
        done: list[str] = []
        try:
            for name, content in changes.items():
                if content is not None:
                    temps[name] = self._temp_file(name, content, self._mode(name))
            for name, version in opened.items():
                path = self.folder / name
                try:
                    on_disk = path.read_bytes()
                except FileNotFoundError:
                    on_disk = None
                if file_version(on_disk) != version:
                    raise _ChangedOnDisk(changed_message)
                originals[name] = (on_disk, self._mode(name))
            for name, content in changes.items():
                if content is None:
                    (self.folder / name).unlink(missing_ok=True)
                else:
                    os.replace(temps[name], self.folder / name)
                    del temps[name]  # only once renamed: a failed rename's temp is removed below
                done.append(name)
        except BaseException:
            for temp in temps.values():
                try:
                    os.unlink(temp)
                except FileNotFoundError:
                    pass
            self._put_back(done, originals)
            raise

    def _mode(self, name: str) -> int:
        try:
            return (self.folder / name).stat().st_mode & 0o777
        except FileNotFoundError:
            return 0o644

    def _temp_file(self, name: str, content: bytes, mode: int) -> str:
        fd, temp = tempfile.mkstemp(dir=self.folder, prefix=f".{name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            # By path, not os.fchmod: that one is Unix-only before Python 3.13.
            os.chmod(temp, mode)
        except BaseException:
            try:
                os.unlink(temp)
            except FileNotFoundError:
                pass
            raise
        return temp

    def _put_back(
        self, names: list[str], originals: Mapping[str, tuple[bytes | None, int]]
    ) -> None:
        """Undo a write that failed partway: each of `names` back to its original (None: it
        didn't exist). A file that can't be put back is logged; Reload then shows the folder."""
        for name in reversed(names):
            content, mode = originals[name]
            path = self.folder / name
            try:
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    os.replace(self._temp_file(name, content, mode), path)
            except OSError as exc:
                log.error("%s could not be put back after a failed write: %s", name, exc.strerror)

    def sync(self) -> ReloadResult:
        """Make the repo's base branch live, if it passes the checks (repo mode only).

        GitHub is read before `_lock` is taken; nothing changes locally when it fails or the
        files fail a check. A head that is already live fetches nothing."""
        repo = self._repo
        if repo is None:
            raise RuntimeError("sync() needs a repo")
        with self._sync_lock:
            if self._retired:
                return self._refused([RETIRED], code="retired")
            try:
                head = repo.reader.head(repo.branch)
                if head == self._live_commit:
                    self._repo_checked([], synced=True)
                    if self._drafts is not None:
                        self._drafts.reconcile()  # an earlier rebase may have failed
                    return ReloadResult(ok=True, version=self._current.version)
                fetched = repo.reader.files_at(head, repo.path, FILES)
            except GitHubError as exc:
                log.warning("knowledge not synced: %s", exc)
                self._repo_checked([str(exc)])
                return self._refused([str(exc)], code="github")
            files = self._repo_files(fetched)
            with self._lock:
                before = self._current.version
                result = self._try(
                    files,
                    self._fetch_url(files),
                    before_live=lambda: self._write_synced(files.raw),
                    how="sync",
                    commit=head,
                )
                if result.ok:
                    self._live_commit = head
                    log.info(
                        "knowledge synced from %s at %s: version %s -> %s",
                        repo.name,
                        head[:7],
                        before,
                        result.version,
                    )
                else:
                    log.warning(
                        "knowledge at %s %s not made live: %s",
                        repo.name,
                        head[:7],
                        "; ".join(result.errors),
                    )
                self._repo_checked(result.errors, synced=result.ok)
            if self._drafts is not None:
                self._drafts.reconcile()
            return result

    def _repo_files(self, fetched: Mapping[str, bytes]) -> FolderFiles:
        return FolderFiles(
            folder=self.folder,
            raw={n: fetched[n] for n in FILES if n in fetched},
            missing=tuple(n for n in FILES if n not in fetched),
        )

    def _write_synced(self, raw: Mapping[str, bytes]) -> None:
        """Make the folder hold exactly `raw`: the repo owns it, so what's on disk is replaced
        (a file the commit doesn't have is removed)."""
        disk = read_folder(self.folder).raw
        changes = {n: raw.get(n) for n in FILES if raw.get(n) != disk.get(n)}
        self._write(changes, {n: file_version(disk.get(n)) for n in changes})

    def _repo_checked(self, problems: list[str], synced: bool = False) -> None:
        repo = self._repo
        if repo is None:
            return
        now = datetime.now(UTC)
        previous = self.repo_status
        self.repo_status = RepoStatus(
            repo=repo.name,
            branch=repo.branch,
            path=repo.path,
            live_commit=self._live_commit,
            checked_at=now,
            synced_at=now if synced else (previous.synced_at if previous else None),
            problems=list(problems),
        )

    def refresh(self) -> ReloadResult:
        """Fetch the offerings again, keeping the live files. Does nothing without an API, or
        while offerings sent over the API replace the folder's."""
        with self._lock:
            url = self._fetch_url(self._files)
            if url is None or self._retired:
                return ReloadResult(ok=True, version=self._current.version)
            return self._try(self._files, url)

    def _try(
        self,
        files: FolderFiles,
        url: str | None,
        before_live: Callable[[], None] | None = None,
        how: str | None = None,
        commit: str | None = None,
    ) -> ReloadResult:
        """Check `files` (with offerings fetched from `url`) and make them live if they pass.

        `before_live` runs after the checks pass and before anything changes; if it raises
        OSError (a save that could not be written), the live version stays. With `how`, files
        that go live are handed to the version log."""
        body = None
        try:
            if url is not None:
                body = self._api.fetch(url)
            knowledge = self._build(files, body)
        except (OfferingsFetchError, KnowledgeError) as exc:
            errors = exc.errors if isinstance(exc, KnowledgeError) else [str(exc)]
            api_errors = [e for e in errors if e.startswith(OFFERINGS_API)]
            if url is not None and api_errors:
                # Only the API's own problems: a broken file is the Reload result's to report.
                self._note(url, api_errors)
                log.warning("offerings not updated; version %s stays live", self._current.version)
            return ReloadResult(ok=False, version=self._current.version, errors=errors)

        if before_live is not None:
            try:
                before_live()
            except _ChangedOnDisk as changed:
                return self._refused([changed.message])
            except OSError as exc:
                log.warning("knowledge file not written: %s", exc.strerror)
                return self._refused([f"the file could not be written ({exc.strerror})"])

        if url is not None:
            self._api.save(url, body)
            self._note(url, [])
        new_version = knowledge.version != self._current.version
        if new_version:
            self._current = knowledge
            log.info("knowledge version %s is live", knowledge.version)
        self._files = files
        kept = self._record(how, files, commit) if how is not None else None
        if new_version and kept is None:
            self._went_live(how or "refresh")
        return ReloadResult(ok=True, version=self._current.version)

    def _record(self, how: str, files: FolderFiles, commit: str | None = None) -> object:
        """Keep the live files as a version: what the recorder returns, None when nothing new
        was kept. A failure is logged (and counts as kept); the version stays live."""
        if self._versions is None:
            return None
        try:
            if commit is None:
                return self._versions.record(how, files.raw, self._current.version)
            return self._versions.record(how, files.raw, self._current.version, commit=commit)
        except Exception as error:
            log.error("knowledge version not kept: %s", type(error).__name__)
            return error

    def _went_live(self, how: str) -> None:
        """Tell the recorder a new version went live without new files to keep (BW-88)."""
        if self._versions is None:
            return
        try:
            self._versions.went_live(how, self._current.version)
        except Exception as error:
            log.error("knowledge change not announced: %s", type(error).__name__)

    def _start_from_repo(self, repo: KnowledgeRepo) -> tuple[Knowledge, FolderFiles]:
        """Start on the base branch when it can be read and passes the checks; otherwise on the
        folder as it is, with the problem kept for the Knowledge page."""
        try:
            head = repo.reader.head(repo.branch)
            fetched = repo.reader.files_at(head, repo.path, FILES)
        except GitHubError as exc:
            log.warning("knowledge not synced at start, starting on the folder: %s", exc)
            return self._start_on_folder([str(exc)])
        files = self._repo_files(fetched)
        try:
            knowledge, files = self._start(files)
        except KnowledgeError as exc:
            log.warning(
                "knowledge at %s %s fails its checks, starting on the folder", repo.name, head[:7]
            )
            return self._start_on_folder(exc.errors)
        try:
            self._write_synced(files.raw)
        except (OSError, _ChangedOnDisk) as exc:
            reason = exc.strerror if isinstance(exc, OSError) else "it changed while writing"
            problem = f"the knowledge folder could not be written ({reason})"
            log.warning("knowledge not synced at start: %s", problem)
            return self._start_on_folder([problem])
        self._live_commit = head
        self._start_how = "sync"
        self._repo_checked([], synced=True)
        log.info("knowledge synced from %s at %s on start", repo.name, head[:7])
        return knowledge, files

    def _start_on_folder(self, problems: list[str]) -> tuple[Knowledge, FolderFiles]:
        """Start on the folder as it is, as the repo couldn't be used (`problems`). A folder that
        doesn't pass either (a new workspace's is empty) raises, with the repo's problems first."""
        self._repo_checked(problems)
        try:
            return self._start()
        except KnowledgeError as exc:
            raise KnowledgeError(list(dict.fromkeys([*problems, *exc.errors]))) from None

    def _start(self, files: FolderFiles | None = None) -> tuple[Knowledge, FolderFiles]:
        files = files if files is not None else read_folder(self.folder)
        if self._sent is None:
            return self._start_own(files)
        try:
            return _checked(files, None, sent=self._sent.body), files
        except KnowledgeError as exc:
            sent_errors = exc.errors
        # The files' own offerings start instead, if they pass (the next list sent replaces
        # them). The sent list is dropped only then: a repo start whose files fail for another
        # reason falls back to the folder, which must still be tried with it.
        started = self._start_own(files)
        self._sent = None
        self._sent_not_live(sent_errors)
        return started

    def _start_own(self, files: FolderFiles) -> tuple[Knowledge, FolderFiles]:
        """Start `files` with their own offerings: offerings.yaml, or fetched from
        offerings_url (or its saved copy)."""
        url = offerings_url(files)
        if url is None:
            return _checked(files, None), files

        try:
            body = self._api.fetch(url)
            knowledge = _checked(files, body)
        except (OfferingsFetchError, KnowledgeError) as exc:
            errors = exc.errors if isinstance(exc, KnowledgeError) else [str(exc)]
            saved = self._api.saved(url)
            if saved is None:
                raise KnowledgeError(
                    [*errors, "offerings API: there is no saved copy of earlier offerings to use"]
                ) from None
            try:
                knowledge = _checked(files, saved)
            except KnowledgeError:
                # The files themselves are broken, or the saved copy no longer fits them.
                raise KnowledgeError(errors) from None
            self._note(url, errors, from_saved_copy=True)
            log.warning("offerings API failed on start; using the saved copy of the offerings")
            return knowledge, files

        self._api.save(url, body)
        self._note(url, [])
        return knowledge, files

    def _note(self, url: str, errors: list[str], from_saved_copy: bool = False) -> None:
        if errors:
            # The lines name the entry and field, never the response body.
            log.warning("%s", "; ".join(errors))
            # A failure after a start from the saved copy still serves the saved copy.
            previous = self.offerings_status
            from_saved_copy = from_saved_copy or (previous is not None and previous.from_saved_copy)
        self.offerings_status = OfferingsStatus(
            url=url, checked_at=datetime.now(UTC), errors=errors, from_saved_copy=from_saved_copy
        )


def _getter(holder) -> Callable[[], KnowledgeHolder]:
    """A holder, or a function giving the one to use now (it is replaced when the workspace's
    knowledge settings change, BW-122)."""
    return holder if callable(holder) else lambda: holder


def _always() -> bool:
    return True


class RefreshThread(threading.Thread):
    """Calls `holder.refresh()` every `interval` seconds until `stop()`, skipping a pass while
    `running()` says no (its workspace is suspended, BW-124). Never raises."""

    def __init__(
        self,
        holder: KnowledgeHolder | Callable[[], KnowledgeHolder],
        interval: float,
        running: Callable[[], bool] = _always,
    ):
        super().__init__(name="wingman-offerings", daemon=True)
        self._holder = _getter(holder)
        self._interval = interval
        self._running = running
        self._stopping = threading.Event()

    def run(self) -> None:
        while not self._stopping.wait(self._interval):
            try:
                if not self._running():
                    continue
                self._holder().refresh()
            except Exception as error:
                log.error("offerings refresh failed: %s", type(error).__name__)

    def stop(self, timeout: float = 10) -> None:
        self._stopping.set()
        if self.is_alive():
            self.join(timeout)


class SyncThread(threading.Thread):
    """Calls `holder.sync()` every `interval` seconds until `stop()` (repo mode), and soon after
    `wake()` (GitHub's webhook, BW-112). Never raises.

    A wake waits until no other wake has come for `settle` seconds, so a burst of pushes runs one
    sync after the last of them instead of one per push. With no `interval`, only a wake syncs.
    A holder with no repo is left alone (its workspace may get one while Wingman runs), and so is
    everything while `running()` says no (its workspace is suspended, BW-124)."""

    def __init__(
        self,
        holder: KnowledgeHolder | Callable[[], KnowledgeHolder],
        interval: float | None,
        settle: float = 1.0,
        running: Callable[[], bool] = _always,
    ):
        super().__init__(name="wingman-knowledge-sync", daemon=True)
        self._holder = _getter(holder)
        self._interval = interval
        self._settle = settle
        self._running = running
        self._stopping = threading.Event()
        self._woken = threading.Event()

    def wake(self) -> None:
        """Sync soon. Returns at once; never waits for the sync."""
        self._woken.set()

    def run(self) -> None:
        while not self._stopping.is_set():
            if self._woken.wait(self._interval):
                # Woken: let a burst settle, then sync once.
                while self._woken.is_set() and not self._stopping.is_set():
                    self._woken.clear()
                    self._stopping.wait(self._settle)
            if self._stopping.is_set():
                return
            try:
                if not self._running():
                    continue
                holder = self._holder()
            except Exception as error:
                log.error("knowledge not synced, it isn't ready: %s", type(error).__name__)
                continue
            if holder.repo is None:
                continue
            try:
                holder.sync()
            except Exception as error:
                log.error("knowledge sync failed: %s", type(error).__name__)
            if holder.drafts is not None:
                # What became of Wingman's pull requests (BW-115); never raises.
                holder.drafts.follow()

    def stop(self, timeout: float = 10) -> None:
        self._stopping.set()
        self._woken.set()
        if self.is_alive():
            self.join(timeout)
