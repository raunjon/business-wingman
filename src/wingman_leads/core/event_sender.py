"""Posting events from the outbox to EVENTS_URL, in order per lead.

Each event is one JSON `POST` of its payload, signed like the relay
(`X-Wingman-Timestamp`, `X-Wingman-Signature-256` over `<timestamp>.<body>` with EVENTS_SECRET),
with `X-Wingman-Event` (its type) and `X-Wingman-Event-Id` (unique, for de-duplication: a
receiver may get an event twice if its answer is lost). A 2xx answer delivers it.

A failed event is tried again after 1, 5 and 15 minutes, then hourly, and is marked dead once it
has been failing for 24 hours (the Settings page lists dead events). A lead's later events wait
behind its earliest undelivered one, so the receiver sees each lead's events in order; a dead
event stops holding them up.
"""

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.channels.relay import sign
from wingman_leads.db.models import Event

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(10.0, connect=5.0)
GIVE_UP_AFTER = timedelta(hours=24)
_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15))
_BATCH = 100


def retry_delay(attempts: int) -> timedelta:
    """How long to wait after the `attempts`-th failed attempt."""
    return _DELAYS[attempts - 1] if attempts <= len(_DELAYS) else timedelta(hours=1)


class EventSender:
    def __init__(
        self,
        url: str,
        secret: str,
        *,
        client: httpx.Client,
        clock: Callable[[], float] = time.time,
    ):
        self._url = url
        self._secret = secret.encode()
        self._client = client
        self._clock = clock

    def deliver_due(self, factory: sessionmaker[Session], *, now: datetime) -> int:
        """Try every event that is due, oldest first, one commit each. Returns how many were
        delivered."""
        delivered = 0
        held: set[int | None] = set()  # leads with an earlier event still undelivered
        with factory() as session:
            pending = session.scalars(
                select(Event).where(Event.status == "pending").order_by(Event.id).limit(_BATCH)
            ).all()
            for event in pending:
                if event.lead_id in held:
                    continue
                if event.next_attempt_at is not None and event.next_attempt_at > now:
                    held.add(event.lead_id)
                    continue
                error = self._post(event)
                event.attempts += 1
                event.last_attempt_at = now
                if event.first_attempt_at is None:
                    event.first_attempt_at = now
                if error is None:
                    event.status = "delivered"
                    event.delivered_at = now
                    event.last_error = None
                    delivered += 1
                else:
                    event.last_error = error
                    if now - event.first_attempt_at >= GIVE_UP_AFTER:
                        event.status = "dead"
                        log.warning("event %s (%s) is dead: %s", event.id, event.type, error)
                    else:
                        event.next_attempt_at = now + retry_delay(event.attempts)
                        held.add(event.lead_id)
                session.commit()
        return delivered

    def _post(self, event: Event) -> str | None:
        """None when delivered; otherwise why not (a status code or an error type)."""
        body = json.dumps(event.payload, ensure_ascii=False, separators=(",", ":")).encode()
        timestamp = str(int(self._clock()))
        headers = {
            "Content-Type": "application/json",
            "X-Wingman-Event": event.type,
            "X-Wingman-Event-Id": event.event_id,
            "X-Wingman-Timestamp": timestamp,
            "X-Wingman-Signature-256": "sha256=" + sign(self._secret, timestamp, body),
        }
        try:
            response = self._client.post(self._url, content=body, headers=headers, timeout=TIMEOUT)
        except httpx.HTTPError as error:
            return type(error).__name__
        if response.is_success:
            return None
        return f"HTTP {response.status_code}"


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
