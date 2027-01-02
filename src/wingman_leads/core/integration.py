"""Where replies to relay leads and events go, and the secrets that sign them (BW-129).

Your system sets them with `PUT /api/integration`; they are kept in `integration_settings` and
win over the workspace's settings (`RELAY_SEND_URL`/`RELAY_SECRET` and `EVENTS_URL`/
`EVENTS_SECRET`, stored in the database or from `.env`: core/workspace_settings.py), which stay the
default for a Wingman with no such system. A part set to null falls back to those.

Each workspace has its own (BW-123): its system sets them with its own key, and nothing of one
workspace's is ever used for another. `.env`'s are the default workspace's.

The relay channel, the event sender and the events hook read `relay()` and `events()` each time
they sign, send or write, so a change applies to the next one with no restart: an event already
waiting is signed with the secret current when it goes out. The default workspace's values live in
memory, loaded at start (`load`) and replaced by `save` once its commit succeeds; another's are
read from the database on each use. Wingman runs as one process (the API, the worker and the event
sender share it); a separate CLI command reads the default's when it starts.

Secrets are never returned, logged or shown: `status()` says only whether each is set.
"""

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.core.workspace_settings import WorkspaceSettings
from wingman_leads.db.models import IntegrationSetting
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.settings import ResolvedSettings

# Set over the API, stored in the workspace's settings, or from `.env`.
Source = Literal["api", "settings", "env"]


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
    def __init__(self, settings: WorkspaceSettings):
        self._settings = settings
        self._stored = Stored(None, None, None)
        self._lock = threading.Lock()
        self._factory: sessionmaker[Session] | None = None

    def load(self, factory: sessionmaker[Session]) -> "Integration":
        """Read what the default workspace's system last set, and keep `factory` to read the
        others' with. Returns itself."""
        self._factory = factory
        with factory() as session:
            self._stored = _read(session, DEFAULT_WORKSPACE_ID)
        return self

    def relay(
        self, workspace_id: int = DEFAULT_WORKSPACE_ID, session: Session | None = None
    ) -> Target | None:
        """Where the workspace's replies go now, or None. `session` is read with for another
        workspace than the default, one of its own when left out; so for `events`."""
        stored, ours = self._now(workspace_id, session)
        return stored.relay or self._target(
            workspace_id, "relay_send_url", ours.relay_send_url, ours.relay_secret
        )

    def events(
        self, workspace_id: int = DEFAULT_WORKSPACE_ID, session: Session | None = None
    ) -> Target | None:
        """Where the workspace's events go now, or None."""
        stored, ours = self._now(workspace_id, session)
        return stored.events or self._target(
            workspace_id, "events_url", ours.events_url, ours.events_secret
        )

    def events_enabled(self, workspace_id: int, session: Session) -> bool:
        """Whether a commit writes the workspace's events: there is somewhere to send them."""
        return self.events(workspace_id, session) is not None

    def updated_at(
        self, workspace_id: int = DEFAULT_WORKSPACE_ID, session: Session | None = None
    ) -> datetime | None:
        """When the workspace's system last set them; None: never."""
        return self._now(workspace_id, session)[0].updated_at

    def _now(self, workspace_id: int, session: Session | None) -> tuple[Stored, ResolvedSettings]:
        if workspace_id == DEFAULT_WORKSPACE_ID:
            return self._stored, self._settings.current()
        if session is None:
            if self._factory is None:
                raise RuntimeError("load() the integration before reading another workspace's")
            with self._factory() as own:
                return self._now(workspace_id, own)
        return _read(session, workspace_id), self._settings.resolve(session, workspace_id)

    def _target(
        self, workspace_id: int, name: str, url: str | None, secret: SecretStr | None
    ) -> Target | None:
        if url is None or secret is None:
            return None
        from_env = workspace_id == DEFAULT_WORKSPACE_ID and name not in self._settings.stored_names
        return Target(url, secret.get_secret_value(), "env" if from_env else "settings")

    def save(
        self,
        session: Session,
        *,
        relay: tuple[str, str] | None,
        events: tuple[str, str] | None,
        by: str,
        now: datetime,
        workspace_id: int = DEFAULT_WORKSPACE_ID,
    ) -> None:
        """Replace both of the workspace's parts (None clears one, back to its settings) and
        commit; the new values apply once the commit succeeded. They must already be checked."""
        with self._lock:
            row = _row(session, workspace_id)
            if row is None:
                row = IntegrationSetting(workspace_id=workspace_id)
                session.add(row)
            row.relay_send_url, row.relay_secret = relay or (None, None)
            row.events_url, row.events_secret = events or (None, None)
            row.updated_at = now
            row.updated_by = by
            session.commit()
            if workspace_id == DEFAULT_WORKSPACE_ID:
                self._stored = _read(session, workspace_id)


def _row(session: Session, workspace_id: int) -> IntegrationSetting | None:
    """The workspace's only row, if it has one."""
    return session.scalar(
        for_workspace(select(IntegrationSetting), IntegrationSetting, workspace_id)
    )


def _read(session: Session, workspace_id: int) -> Stored:
    row = _row(session, workspace_id)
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
