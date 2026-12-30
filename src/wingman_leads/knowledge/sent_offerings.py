"""Offerings the business's own system sends (`PUT /api/offerings`, BW-130), kept in the database.

While a list is kept it replaces the knowledge folder's offerings (offerings.yaml or
offerings_url); `knowledge.holder` reads it at start, so a restart needs no call from that
system. A change that makes a new knowledge version go live writes its `knowledge.changed` event
in the same commit as the row, so it is never lost or sent for a change that didn't happen.
"""

import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.db.models import SentOfferings
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace

# The event's `how` for a version made live by sending offerings or forgetting them.
HOW = "sent"


@dataclass(frozen=True)
class Sent:
    body: bytes  # the list as canonical JSON, as the loader reads it
    sent_at: datetime


def canonical(offerings: list) -> bytes:
    """One list, one body: key order and spacing don't make it a different list."""
    return json.dumps(offerings, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _row(session: Session) -> SentOfferings | None:
    """The workspace's only row, if it has one."""
    return session.scalar(for_workspace(select(SentOfferings), SentOfferings, DEFAULT_WORKSPACE_ID))


class SentOfferingsStore:
    def __init__(self, session_factory: sessionmaker[Session]):
        self._sessions = session_factory

    def load(self) -> Sent | None:
        """The kept list; None when there is none, or the database isn't migrated yet (nothing
        could have been sent to it)."""
        with self._sessions() as session:
            if not inspect(session.connection()).has_table(SentOfferings.__tablename__):
                return None
            row = _row(session)
            return Sent(row.body.encode("utf-8"), row.sent_at) if row is not None else None

    def save(self, body: bytes, at: datetime, went_live: str | None) -> None:
        """Keep `body` as the sent offerings; with `went_live`, the new version it made live is
        announced in the same commit."""
        with self._sessions() as session:
            row = _row(session)
            if row is None:
                session.add(
                    SentOfferings(
                        workspace_id=DEFAULT_WORKSPACE_ID,
                        body=body.decode("utf-8"),
                        sent_at=at,
                    )
                )
            else:
                row.body, row.sent_at = body.decode("utf-8"), at
            self._announce(session, went_live, at)
            session.commit()

    def clear(self, at: datetime, went_live: str | None) -> None:
        """Forget the sent offerings; with `went_live`, announce the version the folder's made
        live, in the same commit."""
        with self._sessions() as session:
            row = _row(session)
            if row is not None:
                session.delete(row)
            self._announce(session, went_live, at)
            session.commit()

    @staticmethod
    def _announce(session: Session, version: str | None, at: datetime) -> None:
        if version is None:
            return
        from wingman_leads.core import events  # core imports knowledge

        events.emit_knowledge_changed(session, version, [], HOW, at)
