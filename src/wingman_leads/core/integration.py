"""Where replies to relay leads and events go, and the secrets that sign them (BW-129).

Your system sets them with `PUT /api/integration`; they are kept in `integration_settings` and
win over `.env`'s `RELAY_SEND_URL`/`RELAY_SECRET` and `EVENTS_URL`/`EVENTS_SECRET`, which stay
the default for a Wingman with no such system. A part set to null falls back to `.env`.

The relay channel, the event sender and the events hook read `relay()` and `events()` each time
they sign, send or write, so a change applies to the next one with no restart: an event already
waiting is signed with the secret current when it goes out. The values live in memory, loaded at
start (`load`) and replaced by `save` once its commit succeeds. Wingman runs as one process (the
API, the worker and the event sender share it); a separate CLI command reads them when it starts.

Secrets are never returned, logged or shown: `status()` says only whether each is set.
"""

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.db.models import IntegrationSetting
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.settings import Settings

Source = Literal["api", "env"]


@dataclass(frozen=True)
class Target:
    """An address and the secret that signs what is posted to it."""

    url: str
    # Never in a repr, so a logged or failed object can't show it.
    secret: str = field(repr=False)
    source: Source = "env"


@dataclass(frozen=True)
class Stored:
    relay: Target | None
    events: Target | None
    updated_at: datetime | None


class Integration:
    def __init__(self, settings: Settings):
        self._env_relay = (
            Target(settings.relay_send_url, settings.relay_secret.get_secret_value(), "env")
            if settings.relay_configured
            else None
        )
        self._env_events = (
            Target(settings.events_url, settings.events_secret.get_secret_value(), "env")
            if settings.events_configured
            else None
        )
        self._stored = Stored(None, None, None)
        self._lock = threading.Lock()

    def load(self, factory: sessionmaker[Session]) -> "Integration":
        """Read what your system last set. Returns itself."""
        with factory() as session:
            self._stored = _read(session)
        return self

    def relay(self) -> Target | None:
        return self._stored.relay or self._env_relay

    def events(self) -> Target | None:
        return self._stored.events or self._env_events

    def events_enabled(self) -> bool:
        """Whether a commit writes events: there is somewhere to send them."""
        return self.events() is not None

    @property
    def updated_at(self) -> datetime | None:
        return self._stored.updated_at

    def save(
        self,
        session: Session,
        *,
        relay: tuple[str, str] | None,
        events: tuple[str, str] | None,
        by: str,
        now: datetime,
    ) -> None:
        """Replace both parts (None clears one, back to `.env`) and commit; the new values apply
        once the commit succeeded. The values must already be checked."""
        with self._lock:
            row = _row(session)
            if row is None:
                row = IntegrationSetting(workspace_id=DEFAULT_WORKSPACE_ID)
                session.add(row)
            row.relay_send_url, row.relay_secret = relay or (None, None)
            row.events_url, row.events_secret = events or (None, None)
            row.updated_at = now
            row.updated_by = by
            session.commit()
            self._stored = _read(session)


def _row(session: Session) -> IntegrationSetting | None:
    """The workspace's only row, if it has one."""
    return session.scalar(
        for_workspace(select(IntegrationSetting), IntegrationSetting, DEFAULT_WORKSPACE_ID)
    )


def _read(session: Session) -> Stored:
    row = _row(session)
    if row is None:
        return Stored(None, None, None)
    relay = (
        Target(row.relay_send_url, row.relay_secret, "api")
        if row.relay_send_url and row.relay_secret
        else None
    )
    events = (
        Target(row.events_url, row.events_secret, "api")
        if row.events_url and row.events_secret
        else None
    )
    return Stored(relay, events, row.updated_at)
