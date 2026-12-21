"""Push updates (BW-55): every open page learns at once that something may have changed.

A `ChangeFeed` watches a sessionmaker: any commit that wrote something (a message stored by the
webhook or the simulator, a draft published by the worker thread, a delivery tick, an owner
action) bumps its version and wakes every waiting `/events` stream, whatever thread committed.

A wake is only a hint. The stream then reads the BW-52 cursor (one query) and tells its page
"changed" only when the cursor moved, so a commit that changed nothing a page shows (a worker
claim, a 0-row "mark read") costs one query per open tab and no request.

Wingman is one process on one database file, so an in-process fan-out is enough; a second process
would need Postgres LISTEN/NOTIFY here instead (see decision 60 in docs/decisions.jsonl).
"""

import asyncio
import threading

from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

_WROTE = "wingman_changes_wrote"


class ChangeFeed:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._version = 0
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._watched: set[int] = set()

    @property
    def version(self) -> int:
        return self._version

    def watch(self, factory: sessionmaker[Session]) -> None:
        """Publish after every commit, made with `factory`, that wrote something. Idempotent."""
        if id(factory) in self._watched:
            return
        self._watched.add(id(factory))

        @event.listens_for(factory, "after_flush")
        def _flushed(session, _context):
            session.info[_WROTE] = True

        @event.listens_for(factory, "do_orm_execute")
        def _executed(state):
            # Bulk `update(...)`/`delete(...)` statements skip the flush.
            if state.is_update or state.is_delete or state.is_insert:
                state.session.info[_WROTE] = True

        @event.listens_for(factory, "after_commit")
        def _committed(session):
            if session.info.pop(_WROTE, False):
                self.publish()

        @event.listens_for(factory, "after_rollback")
        def _rolled_back(session):
            session.info.pop(_WROTE, None)

    def publish(self) -> None:
        """Something changed: wake every stream. Safe from any thread."""
        with self._lock:
            self._version += 1
            waiters = list(self._waiters)
        for loop, woken in waiters:
            try:
                loop.call_soon_threadsafe(woken.set)
            except RuntimeError:  # that stream's loop has closed
                pass

    async def wait(self, since: int, timeout: float) -> int:
        """Until the version passes `since` or `timeout` seconds go by; returns the version."""
        woken = asyncio.Event()
        waiter = (asyncio.get_running_loop(), woken)
        with self._lock:
            if self._version != since:
                return self._version
            self._waiters.add(waiter)
        try:
            await asyncio.wait_for(woken.wait(), timeout)
        except TimeoutError:
            pass
        finally:
            with self._lock:
                self._waiters.discard(waiter)
        return self._version

    @property
    def listeners(self) -> int:
        """Streams waiting right now."""
        with self._lock:
            return len(self._waiters)
