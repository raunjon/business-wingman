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

Readers take ``holder.current`` once and use that object for the whole draft. The
swap is a single reference assignment and ``Knowledge`` objects are not changed
after loading, so a draft in progress keeps one consistent version even if a reload
lands halfway through.
"""

import logging
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from wingman_leads.knowledge.check import check_knowledge
from wingman_leads.knowledge.loader import (
    OFFERINGS_API,
    FolderFiles,
    build_knowledge,
    offerings_url,
    read_folder,
)
from wingman_leads.knowledge.models import Knowledge, KnowledgeError
from wingman_leads.knowledge.offerings_api import OfferingsApi, OfferingsFetchError

log = logging.getLogger(__name__)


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
        self._current, self._files = self._start()

    @property
    def current(self) -> Knowledge:
        return self._current

    def reload(self) -> ReloadResult:
        """Read the files again (and fetch the offerings, if they come from an API)."""
        # The lock serialises reloads and refreshes, so a slow one of older content can never
        # swap in after a newer one. Readers never take it.
        with self._lock:
            files = read_folder(self.folder)
            return self._try(files, offerings_url(files))

    def refresh(self) -> ReloadResult:
        """Fetch the offerings again, keeping the live files. Does nothing without an API."""
        with self._lock:
            url = offerings_url(self._files)
            if url is None:
                return ReloadResult(ok=True, version=self._current.version)
            return self._try(self._files, url)

    def _try(self, files: FolderFiles, url: str | None) -> ReloadResult:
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

        if url is not None:
            self._api.save(url, body)
            self._note(url, [])
        if knowledge.version != self._current.version:
            self._current = knowledge
            log.info("knowledge version %s is live", knowledge.version)
        self._files = files
        return ReloadResult(ok=True, version=self._current.version)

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
            log.warning("offerings API: %s", "; ".join(errors))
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
