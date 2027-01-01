"""Each workspace's knowledge (BW-122): one `KnowledgeHolder` a workspace, made when first used.

`Holders.get(workspace_id)` is the way to a workspace's knowledge. The default workspace's holder
is loaded at start and kept by the app, as before: Wingman doesn't start without it. Any other
workspace's is built from its own settings the first time something asks for it. One that doesn't
load, or doesn't pass the checks, is **not ready**: `get` raises `KnowledgeNotReady` with the
problems, and nothing else is affected. It is tried again when asked for after a short while, or
at once with `retry` (Reload, or GitHub's webhook). `soon` is `get` for the worker, which goes over
every workspace: it leaves a slow build to a thread of its own.

`EachWorkspace` runs what is done for every active workspace at an interval (BW-124): `refresh`,
which fetches offerings again, and the regular check of each workspace's repo.

When a workspace's knowledge settings change, `drop` forgets its holder and the next use builds
one from the new settings. A build that was under way with the old settings is never kept. The
dropped holder is paused and retired before the new one is built, so the two never write the
workspace's files or versions at the same time.
"""

import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID
from wingman_leads.knowledge.holder import KnowledgeHolder, SyncThread
from wingman_leads.knowledge.models import KnowledgeError

log = logging.getLogger(__name__)

# A workspace that isn't ready is built again when asked for this long after the last try, so its
# requests don't each read GitHub or its offerings API.
RETRY_SECONDS = 10.0
# How long a request waits for a build another one started.
WAIT_SECONDS = 5.0
# How long after the last try the worker has one that isn't ready built again: a repo or an
# offerings API that is broken is asked once a minute, not on every pass.
SOON_RETRY_SECONDS = 60.0
# How long the worker waits for a build it started: enough for a folder, and all that a slow GitHub
# or offerings API can take from the other workspaces.
SOON_WAIT_SECONDS = 1.0

STILL_LOADING = "the knowledge is still being loaded; try again in a moment"
FAILED = "the knowledge could not be loaded; the reason is in Wingman's log"

# Makes a workspace's holder, given the one it replaces (already retired) if there was one.
# Raises `KnowledgeError` when the knowledge has problems.
Build = Callable[[int, KnowledgeHolder | None], KnowledgeHolder]


class KnowledgeNotReady(Exception):
    """A workspace's knowledge doesn't load or doesn't pass its checks; `problems` says why."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class _Entry:
    # Held while building, so one request builds and the others wait for it.
    building: threading.Lock = field(default_factory=threading.Lock)
    holder: KnowledgeHolder | None = None
    # The holder dropped last, until another takes its place.
    old: KnowledgeHolder | None = None
    problems: list[str] | None = None
    tried_at: float = 0.0
    # Counts the drops, so a build started before one isn't kept after it.
    drops: int = 0
    syncer: SyncThread | None = None
    # The build `soon` started.
    loader: threading.Thread | None = None
    # The problems last logged, so the same ones aren't logged at every try.
    logged: list[str] | None = None


class Holders:
    def __init__(
        self,
        default: Callable[[], KnowledgeHolder],
        build: Build,
        *,
        retry_seconds: float = RETRY_SECONDS,
        wait_seconds: float = WAIT_SECONDS,
        settle: float = 1.0,
        active: Callable[[int], bool] | None = None,
    ):
        self._default = default
        self._build = build
        # Whether a workspace is active now: a suspended one's syncer does nothing, even when
        # GitHub's webhook wakes it (BW-124). None: every workspace is.
        self._active = active or (lambda workspace_id: True)
        self._retry_seconds = retry_seconds
        self._wait_seconds = wait_seconds
        self._settle = settle
        self._entries: dict[int, _Entry] = {}
        # Guards the entries' fields; never held while building.
        self._lock = threading.Lock()
        self._stopped = False

    def get(self, workspace_id: int, *, retry: bool = False) -> KnowledgeHolder:
        """The workspace's holder, built now if it has none. Raises `KnowledgeNotReady`; with
        `retry`, only after trying again."""
        if workspace_id == DEFAULT_WORKSPACE_ID:
            return self._default()
        entry = self._entry(workspace_id)
        asked = time.monotonic()
        if (holder := self._ready(entry, asked, retry)) is not None:
            return holder
        if not entry.building.acquire(timeout=self._wait_seconds):
            raise KnowledgeNotReady([STILL_LOADING])
        try:
            while True:
                # Built, or found not ready, while this one waited: that answers a retry too.
                if (holder := self._ready(entry, asked, retry)) is not None:
                    return holder
                self._try(workspace_id, entry)
        finally:
            entry.building.release()

    def soon(self, workspace_id: int) -> KnowledgeHolder:
        """The workspace's holder if it is ready, without holding the caller up (BW-124): one that
        needs building is built on a thread of its own, waited for only a moment, and is there on a
        later call. Raises `KnowledgeNotReady` meanwhile, with the last try's problems."""
        if workspace_id == DEFAULT_WORKSPACE_ID:
            return self._default()
        entry = self._entry(workspace_id)
        started = None
        with self._lock:
            if entry.holder is not None:
                return entry.holder
            tried = time.monotonic() - entry.tried_at
            due = entry.problems is None or tried >= SOON_RETRY_SECONDS
            going = entry.loader is not None and entry.loader.is_alive()
            if due and not going and not self._stopped:
                started = entry.loader = threading.Thread(
                    target=self._load,
                    args=(workspace_id,),
                    name=f"wingman-knowledge-{workspace_id}",
                    daemon=True,
                )
                started.start()
        if started is not None:
            started.join(SOON_WAIT_SECONDS)
        with self._lock:
            if entry.holder is not None:
                return entry.holder
            raise KnowledgeNotReady(list(entry.problems or [STILL_LOADING]))

    def peek(self, workspace_id: int) -> list[str] | None:
        """The problems of the workspace's knowledge as it was last found, without building or
        waiting: none when it is ready, and None when nothing has asked for it yet."""
        if workspace_id == DEFAULT_WORKSPACE_ID:
            return []
        entry = self._entry(workspace_id)
        with self._lock:
            if entry.holder is not None:
                return []
            return None if entry.problems is None else list(entry.problems)

    def _load(self, workspace_id: int) -> None:
        try:
            self.get(workspace_id, retry=True)
        except KnowledgeNotReady:
            pass  # kept for the next call, and logged

    def refresh(self, workspace_id: int) -> None:
        """Fetch the workspace's offerings again, if its settings.yaml says where from. Knowledge
        that isn't ready is tried again."""
        try:
            holder = self.get(workspace_id)
        except KnowledgeNotReady:
            return
        holder.refresh()

    def _ready(self, entry: _Entry, asked: float, retry: bool) -> KnowledgeHolder | None:
        """The holder, or None when it is time to build one; raises while it isn't ready."""
        with self._lock:
            if entry.holder is not None:
                return entry.holder
            if entry.problems is not None:
                recent = entry.tried_at >= asked - (0 if retry else self._retry_seconds)
                if recent:
                    raise KnowledgeNotReady(list(entry.problems))
            return None

    def _try(self, workspace_id: int, entry: _Entry) -> None:
        """Build once, and keep what came of it unless the settings changed meanwhile."""
        with self._lock:
            drops, old = entry.drops, entry.old
        holder, problems = None, None
        try:
            if old is not None:
                with old.paused():
                    old.retire()
            holder = self._build(workspace_id, old)
        except KnowledgeError as exc:
            problems = list(exc.errors)
        except Exception as error:
            # Only the type: the text could quote a path or a setting.
            log.error("workspace %d: knowledge not loaded: %s", workspace_id, type(error).__name__)
            problems = [FAILED]
        with self._lock:
            if entry.drops != drops:
                if holder is not None:
                    entry.old = holder
                return
            entry.holder, entry.problems = holder, problems
            entry.tried_at = time.monotonic()
            if holder is not None:
                entry.old = None
            new = problems != entry.logged
            entry.logged = problems
        if problems is not None and new:
            log.warning("workspace %d: knowledge not ready: %s", workspace_id, "; ".join(problems))

    def drop(self, workspace_id: int) -> None:
        """The workspace's knowledge settings changed: the next `get` builds from the new ones.
        Returns at once. The default workspace's holder is the app's to replace."""
        with self._lock:
            entry = self._entries.get(workspace_id)
            if entry is None:
                return
            entry.drops += 1
            entry.old = entry.holder or entry.old
            entry.holder = entry.problems = None

    def sync_soon(self, workspace_id: int) -> None:
        """GitHub says the workspace's repo changed, or it is time to check it: sync it soon, on
        a thread of its own, so a slow one never holds up another workspace's. Never waits."""
        entry = self._entry(workspace_id)
        with self._lock:
            if self._stopped:
                return
            if entry.syncer is None:
                entry.syncer = SyncThread(
                    lambda: self.get(workspace_id, retry=True),
                    interval=None,
                    settle=self._settle,
                    running=lambda: self._active(workspace_id),
                )
                entry.syncer.start()
            entry.syncer.wake()

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            syncers = [e.syncer for e in self._entries.values() if e.syncer is not None]
        for syncer in syncers:
            syncer.stop()

    def _entry(self, workspace_id: int) -> _Entry:
        with self._lock:
            return self._entries.setdefault(workspace_id, _Entry())


class EachWorkspace(threading.Thread):
    """Every `interval` seconds until `stop()`, runs `job(workspace_id)` for each of
    `workspaces()`, each on a thread of its own, so a slow one holds up nobody else's. One whose
    last run is still going is left to finish. Never raises."""

    def __init__(
        self,
        name: str,
        interval: float,
        workspaces: Callable[[], Iterable[int]],
        job: Callable[[int], None],
    ):
        super().__init__(name=name, daemon=True)
        self._interval = interval
        self._workspaces = workspaces
        self._job = job
        self._stopping = threading.Event()
        self._going: dict[int, threading.Thread] = {}

    def run(self) -> None:
        while not self._stopping.wait(self._interval):
            try:
                self._start_each()
            except Exception as error:
                log.error("%s: pass failed: %s", self.name, type(error).__name__)

    def _start_each(self) -> None:
        self._going = {w: t for w, t in self._going.items() if t.is_alive()}
        for workspace_id in self._workspaces():
            if workspace_id in self._going:
                continue
            one = threading.Thread(
                target=self._one,
                args=(workspace_id,),
                name=f"{self.name}-{workspace_id}",
                daemon=True,
            )
            self._going[workspace_id] = one
            one.start()

    def _one(self, workspace_id: int) -> None:
        try:
            self._job(workspace_id)
        except Exception as error:
            log.error("workspace %d: %s failed: %s", workspace_id, self.name, type(error).__name__)

    def stop(self, timeout: float = 10) -> None:
        """Start no more, and wait up to `timeout` for those going on."""
        self._stopping.set()
        until = time.monotonic() + timeout
        if self.is_alive():
            self.join(timeout)
        for one in list(self._going.values()):
            one.join(max(0.0, until - time.monotonic()))
