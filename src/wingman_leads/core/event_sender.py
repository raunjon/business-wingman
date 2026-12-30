"""Posting events from the outbox to EVENTS_URL, in order per lead.

The URL and secret come from `target` when it is given (`core/integration.py`: what your system
set over the API, else `.env`), read for each event, so an event waiting is signed with the
secret current when it goes out. With none set, a pass sends nothing and the events wait.

Each event is one JSON `POST` of its payload, signed like the relay
(`X-Wingman-Timestamp`, `X-Wingman-Signature-256` over `<timestamp>.<body>` with EVENTS_SECRET),
with `X-Wingman-Event` (its type) and `X-Wingman-Event-Id` (unique, for de-duplication: a
receiver may get an event twice if its answer is lost). A 2xx answer delivers it.

A failed event is tried again after 1, 5 and 15 minutes, then hourly, and is marked dead once it
has been failing for 24 hours (the Settings page lists dead events). A lead's later events wait
behind its earliest undelivered one, so the receiver sees each lead's events in order; a dead
event stops holding them up.

`retry` (`POST /api/events/{id}/retry`) puts a dead event back in line. It takes `_SENDING`,
which a delivery pass holds while it checks, posts and records each event, and the pass checks
that the event is still its lead's earliest undelivered one just before posting it: a pass picks
its heads up front, so without that a head picked before a retry could go out ahead of the
retried event.
"""

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.channels.relay import sign
from wingman_leads.db.models import Event
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(10.0, connect=5.0)
GIVE_UP_AFTER = timedelta(hours=24)
_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15))
_BATCH = 100
# Held while one event is checked, posted and recorded, and by `retry`: the sender runs in the
# app's process, like the API, so a retry never lands between the check and the post.
_SENDING = threading.Lock()


def retry_delay(attempts: int) -> timedelta:
    """How long to wait after the `attempts`-th failed attempt."""
    return _DELAYS[attempts - 1] if attempts <= len(_DELAYS) else timedelta(hours=1)


class _Target(Protocol):
    url: str
    secret: str


class EventSender:
    def __init__(
        self,
        url: str | None = None,
        secret: str | None = None,
        *,
        client: httpx.Client,
        clock: Callable[[], float] = time.time,
        target: Callable[[], _Target | None] | None = None,
    ):
        self._url = url
        self._secret = secret.encode() if secret else b""
        self._client = client
        self._clock = clock
        self._target = target

    def _current(self) -> tuple[str, bytes] | None:
        """Where to post and the secret to sign with now; None with nowhere to post."""
        if self._target is None:
            return (self._url, self._secret) if self._url else None
        target = self._target()
        return None if target is None else (target.url, target.secret.encode())

    def deliver_due(self, factory: sessionmaker[Session], *, now: datetime) -> int:
        """Try what is due, one commit per event, at most `_BATCH` attempts. Returns how many
        were delivered.

        Only each lead's earliest undelivered event can go, so the pass starts from those that
        are due (oldest first), never from a window of the oldest events: a lead whose events
        wait for a retry must not keep every other lead's events out of the batch. After a
        lead's event is delivered, its next event follows in the same pass if it is due.

        The target is read again before each event: when it is cleared mid-pass (BW-129), the
        pass stops and leaves the rest untouched, with no attempt counted."""
        delivered = attempts = 0
        if self._current() is None:
            return 0
        with factory() as session:
            for head in session.scalars(_due_heads(now)).all():
                event: Event | None = head
                while event is not None and attempts < _BATCH:
                    with _SENDING:
                        # End the read so the check sees a retry committed since the heads
                        # were picked.
                        session.commit()
                        if not _still_first(session, event):
                            break
                        current = self._current()
                        if current is None:
                            return delivered
                        attempts += 1
                        ok = self._attempt(event, now, current)
                        session.commit()
                    if not ok:
                        break
                    delivered += 1
                    event = session.scalar(_next_due(event, now))
                session.commit()
                if attempts >= _BATCH:
                    break
        return delivered

    def _attempt(self, event: Event, now: datetime, current: tuple[str, bytes]) -> bool:
        """Post one event to `current` and record the outcome on it (the caller commits)."""
        error = self._post(event, current)
        event.attempts += 1
        event.last_attempt_at = now
        if event.first_attempt_at is None:
            event.first_attempt_at = now
        if error is None:
            event.status = "delivered"
            event.delivered_at = now
            event.last_error = None
            return True
        event.last_error = error
        if now - event.first_attempt_at >= GIVE_UP_AFTER:
            event.status = "dead"
            log.warning("event %s (%s) is dead: %s", event.id, event.type, error)
        else:
            event.next_attempt_at = now + retry_delay(event.attempts)
        return False

    def _post(self, event: Event, current: tuple[str, bytes]) -> str | None:
        """None when delivered; otherwise why not (a status code or an error type)."""
        url, secret = current
        body = json.dumps(event.payload, ensure_ascii=False, separators=(",", ":")).encode()
        timestamp = str(int(self._clock()))
        headers = {
            "Content-Type": "application/json",
            "X-Wingman-Event": event.type,
            "X-Wingman-Event-Id": event.event_id,
            "X-Wingman-Timestamp": timestamp,
            "X-Wingman-Signature-256": "sha256=" + sign(secret, timestamp, body),
        }
        try:
            response = self._client.post(url, content=body, headers=headers, timeout=TIMEOUT)
        except httpx.HTTPError as error:
            return type(error).__name__
        if response.is_success:
            return None
        return f"HTTP {response.status_code}"


def retry(session: Session, event: Event) -> None:
    """Put a dead event back in line: due now, with a fresh 24 hours. It goes before the lead's
    later waiting events, which wait for it again. Commits."""
    with _SENDING:
        session.refresh(event)
        if event.status != "dead":
            raise ValueError(f"event {event.id} is {event.status}, not dead")
        event.status = "pending"
        event.next_attempt_at = None
        event.first_attempt_at = None
        session.commit()


class EventThread(threading.Thread):
    """Delivers due events every `interval` seconds until `stop()`. Never raises."""

    def __init__(self, sender: EventSender, factory, clock: Callable[[], datetime], interval):
        super().__init__(name="wingman-events", daemon=True)
        self._sender = sender
        self._factory = factory
        self._clock = clock
        self._interval = interval
        self._stopping = threading.Event()

    def run(self) -> None:
        while not self._stopping.wait(self._interval):
            try:
                self._sender.deliver_due(self._factory, now=self._clock())
            except Exception as error:
                log.error("event delivery pass failed: %s", type(error).__name__)

    def stop(self, timeout: float = 10) -> None:
        self._stopping.set()
        if self.is_alive():
            self.join(timeout)


def _is_due(now: datetime):
    return or_(Event.next_attempt_at.is_(None), Event.next_attempt_at <= now)


def _due_heads(now: datetime):
    """Each lead's earliest undelivered event, where that one is due, oldest first."""
    heads = (
        for_workspace(select(func.min(Event.id)), Event, DEFAULT_WORKSPACE_ID)
        .where(Event.status == "pending")
        .group_by(Event.lead_id)
    ).scalar_subquery()
    return (
        for_workspace(select(Event), Event, DEFAULT_WORKSPACE_ID)
        .where(Event.id.in_(heads), _is_due(now))
        .order_by(Event.id)
        .limit(_BATCH)
    )


def _same_lead(event: Event):
    return Event.lead_id.is_(None) if event.lead_id is None else Event.lead_id == event.lead_id


def _still_first(session: Session, event: Event) -> bool:
    """Whether the event is still pending and its lead's earliest pending event."""
    session.refresh(event)
    if event.status != "pending":
        return False
    first = session.scalar(
        for_workspace(select(func.min(Event.id)), Event, DEFAULT_WORKSPACE_ID).where(
            Event.status == "pending", _same_lead(event)
        )
    )
    return first == event.id


def _next_due(event: Event, now: datetime):
    """The same lead's next undelivered event, if it is due."""
    nxt = (
        for_workspace(select(func.min(Event.id)), Event, DEFAULT_WORKSPACE_ID)
        .where(
            Event.status == "pending",
            Event.lead_id.is_(event.lead_id)
            if event.lead_id is None
            else Event.lead_id == event.lead_id,
            Event.id > event.id,
        )
        .scalar_subquery()
    )
    return for_workspace(select(Event), Event, DEFAULT_WORKSPACE_ID).where(
        Event.id == nxt, _is_due(now)
    )
