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

Readers take ``holder.current`` once and use that object for the whole draft. The
swap is a single reference assignment and ``Knowledge`` objects are not changed
after loading, so a draft in progress keeps one consistent version even if a reload
lands halfway through.
"""

import logging
import os
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from wingman_leads.knowledge.check import check_knowledge
from wingman_leads.knowledge.loader import (
    FILES,
    OFFERINGS_API,
    OFFERINGS_FILE,
    FolderFiles,
    build_knowledge,
    file_version,
    offerings_url,
    read_folder,
)
from wingman_leads.knowledge.models import Knowledge, KnowledgeError
from wingman_leads.knowledge.offerings_api import OfferingsApi, OfferingsFetchError

log = logging.getLogger(__name__)

CHANGED_SINCE_OPENED = (
    "This file changed since you opened it, so your edit was not saved. "
    "Copy your changes, open the file again and reapply them."
)
OFFERINGS_FROM_API = (
    f"{OFFERINGS_FILE}: the offerings come from offerings_url in settings.yaml, "
    "so they are changed there, not here"
)

CHANGED_ON_DISK = (
    "A knowledge file was changed in the folder since the live version was loaded, so nothing "
    "was restored. Reload it on the Settings page, or undo that change, and restore again."
)


class _ChangedOnDisk(Exception):
    """A file was changed on disk while a dashboard save or restore was being checked."""

    def __init__(self, message: str = CHANGED_SINCE_OPENED):
        super().__init__(message)
        self.message = message


class VersionRecorder(Protocol):
    """Where the files of each version that goes live are kept (`versions.VersionLog`)."""

    def record(self, how, raw: Mapping[str, bytes], version: str) -> object: ...

    def went_live(self, how: str, version: str) -> None:
        """A new version went live with the same files: only the fetched offerings changed."""


@dataclass(frozen=True)
class ReloadResult:
    ok: bool
    version: str  # the live version after the reload: the new one, or the kept one
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class OfferingsStatus:
    """How the last fetch from `offerings_url` went, for the Settings page."""

    url: str
    checked_at: datetime
    errors: list[str] = field(default_factory=list)  # empty when it was accepted
    # True when the live offerings are the saved copy, because the API failed on start.
    from_saved_copy: bool = False


def _checked(files: FolderFiles, offerings_json: bytes | None) -> Knowledge:
    knowledge = build_knowledge(files, offerings_json)
    problems = check_knowledge(knowledge)
    if problems:
        raise KnowledgeError(problems)
    return knowledge


class KnowledgeHolder:
    def __init__(self, folder: Path, offerings_api: OfferingsApi | None = None):
        self.folder = Path(folder)
        self._api = offerings_api if offerings_api is not None else OfferingsApi()
        self._lock = threading.Lock()
        self.offerings_status: OfferingsStatus | None = None
        self._versions: VersionRecorder | None = None
        self._current, self._files = self._start()

    def keep_versions(self, recorder: VersionRecorder) -> None:
        """From now on, hand each set of files that goes live to `recorder`, starting with the
        live one."""
        with self._lock:
            self._versions = recorder
            self._record("start", self._files)

    @property
    def current(self) -> Knowledge:
        return self._current

    def reload(self) -> ReloadResult:
        """Read the files again (and fetch the offerings, if they come from an API)."""
        # The lock serialises reloads and refreshes, so a slow one of older content can never
        # swap in after a newer one. Readers never take it.
        with self._lock:
            files = read_folder(self.folder)
            return self._try(files, offerings_url(files), how="reload")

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
        with self._lock:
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
                offerings_url(files),
                before_live=lambda: self._write({name: content}, {name: opened}),
                how="save",
            )
            if result.ok:
                log.info(
                    "%s saved from the dashboard: version %s -> %s", name, before, result.version
                )
            return result

    def _refused(self, errors: list[str]) -> ReloadResult:
        return ReloadResult(ok=False, version=self._current.version, errors=errors)

    def restore(self, files: Mapping[str, str]) -> ReloadResult:
        """Make `files` (name -> text, a kept version's files) the folder's files again, if they
        pass the checks. A file the version didn't have is removed. Nothing is overwritten if a
        file it changes was edited on disk since the live version was loaded."""
        unknown = sorted(n for n in files if n not in FILES)
        if unknown:
            return self._refused([f"{n!r} is not one of the knowledge files" for n in unknown])
        raw = {n: files[n].encode("utf-8") for n in FILES if n in files}
        with self._lock:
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
                offerings_url(restored),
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

    def refresh(self) -> ReloadResult:
        """Fetch the offerings again, keeping the live files. Does nothing without an API."""
        with self._lock:
            url = offerings_url(self._files)
            if url is None:
                return ReloadResult(ok=True, version=self._current.version)
            return self._try(self._files, url)

    def _try(
        self,
        files: FolderFiles,
        url: str | None,
        before_live: Callable[[], None] | None = None,
        how: str | None = None,
    ) -> ReloadResult:
        """Check `files` (with offerings fetched from `url`) and make them live if they pass.

        `before_live` runs after the checks pass and before anything changes; if it raises
        OSError (a save that could not be written), the live version stays. With `how`, files
        that go live are handed to the version log."""
        body = None
        try:
            if url is not None:
                body = self._api.fetch(url)
            knowledge = _checked(files, body)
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
        kept = self._record(how, files) if how is not None else None
        if new_version and kept is None:
            self._went_live(how or "refresh")
        return ReloadResult(ok=True, version=self._current.version)

    def _record(self, how: str, files: FolderFiles) -> object:
        """Keep the live files as a version: what the recorder returns, None when nothing new
        was kept. A failure is logged (and counts as kept); the version stays live."""
        if self._versions is None:
            return None
        try:
            return self._versions.record(how, files.raw, self._current.version)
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

    def _start(self) -> tuple[Knowledge, FolderFiles]:
        files = read_folder(self.folder)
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


class RefreshThread(threading.Thread):
    """Calls `holder.refresh()` every `interval` seconds until `stop()`. Never raises."""

    def __init__(self, holder: KnowledgeHolder, interval: float):
        super().__init__(name="wingman-offerings", daemon=True)
        self._holder = holder
        self._interval = interval
        self._stopping = threading.Event()

    def run(self) -> None:
        while not self._stopping.wait(self._interval):
            try:
                self._holder.refresh()
            except Exception as error:
                log.error("offerings refresh failed: %s", type(error).__name__)

    def stop(self, timeout: float = 10) -> None:
        self._stopping.set()
        if self.is_alive():
            self.join(timeout)
