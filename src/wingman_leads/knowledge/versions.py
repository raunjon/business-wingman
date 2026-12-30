"""Knowledge versions (BW-59): the knowledge files as each version went live, kept in the database.

Everyone signs in with one shared password, so a bad edit can't be traced to a person; instead
every set of files that goes live (from a dashboard save, a Reload, a restore or a sync from a
repo, and the one live at start) is kept, newest first, so it can be seen, compared and restored.
Only the newest `KEEP` of each workspace are kept. A copy is added only when the files differ from
the newest one kept: an offerings refresh, or a Reload with nothing changed, adds nothing. A sync
(BW-111) is kept, with its commit, whenever the commit is new, even with the same files, and sends
`knowledge.synced`.

Offerings fetched from `offerings_url` are not kept: only the files are. Restoring a version puts
its files back and fetches the offerings again.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.db.base import utcnow
from wingman_leads.db.models import KnowledgeHow, KnowledgeVersion
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace
from wingman_leads.knowledge.loader import FILES

KEEP = 50


@dataclass(frozen=True)
class SavedVersion:
    id: int
    version: str
    went_live_at: datetime
    how: KnowledgeHow
    changed: list[str]
    files: dict[str, str]  # file name -> text, only the files that existed
    commit: str | None = None  # the repo commit, for a `sync`


def as_text(raw: Mapping[str, bytes]) -> dict[str, str]:
    """The knowledge files as text, in the usual order."""
    return {n: raw[n].decode("utf-8", errors="replace") for n in FILES if n in raw}


def changed_files(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    """The files that differ (or exist in only one of the two), in the usual order."""
    return [n for n in FILES if before.get(n) != after.get(n)]


class VersionLog:
    """One workspace's kept versions (BW-122). `events_on` says whether it has
    somewhere to send its events; None for the default workspace, whose sessions say."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        workspace_id: int = DEFAULT_WORKSPACE_ID,
        events_on: Callable[[Session], bool] | None = None,
    ):
        self._sessions = session_factory
        self._workspace_id = workspace_id
        self._events_on = events_on

    def record(
        self,
        how: KnowledgeHow,
        raw: Mapping[str, bytes],
        version: str,
        at: datetime | None = None,
        *,
        commit: str | None = None,
    ) -> SavedVersion | None:
        """Keep `raw` as the newest version, unless the newest one kept has the same files (and,
        for a sync, the same commit)."""
        from wingman_leads.core import events  # core imports knowledge

        files = as_text(raw)
        with self._sessions() as session:
            newest = session.scalars(
                for_workspace(select(KnowledgeVersion), KnowledgeVersion, self._workspace_id)
                .order_by(KnowledgeVersion.id.desc())
                .limit(1)
            ).first()
            same_files = newest is not None and newest.files == files
            if same_files and (commit is None or newest.commit == commit):
                return None
            row = KnowledgeVersion(
                workspace_id=self._workspace_id,
                version=version,
                went_live_at=at or utcnow(),
                how=how,
                # The first one kept has nothing before it to compare with.
                changed=changed_files(newest.files, files) if newest else [],
                files=files,
                commit=commit,
            )
            session.add(row)
            session.flush()
            # In the same transaction, so each is sent once and only if the version is kept. A
            # sync with the same files can still be a new version: offerings fetched from
            # `offerings_url` changed, and nothing else will announce it (`went_live` isn't
            # called once a row is kept).
            if newest is not None and (not same_files or newest.version != version):
                events.emit_knowledge_changed(
                    session, version, list(row.changed), how, row.went_live_at, **self._to(session)
                )
            if commit is not None:
                events.emit_knowledge_synced(
                    session, version, commit, row.went_live_at, **self._to(session)
                )
            old = session.scalars(
                for_workspace(select(KnowledgeVersion.id), KnowledgeVersion, self._workspace_id)
                .order_by(KnowledgeVersion.id.desc())
                .offset(KEEP)
            ).all()
            if old:
                session.execute(
                    for_workspace(
                        delete(KnowledgeVersion), KnowledgeVersion, self._workspace_id
                    ).where(KnowledgeVersion.id.in_(old))
                )
            session.commit()
            return _saved(row)

    def went_live(self, how: str, version: str, at: datetime | None = None) -> None:
        """A new version went live with the files of the newest one kept: only the offerings
        fetched from `offerings_url` changed. Nothing is kept; `knowledge.changed` is sent
        with no files."""
        from wingman_leads.core import events  # core imports knowledge

        with self._sessions() as session:
            events.emit_knowledge_changed(
                session, version, [], how, at or utcnow(), **self._to(session)
            )
            session.commit()

    def _to(self, session: Session) -> dict:
        """Whose events these are, and whether that workspace has somewhere to send them."""
        on = self._events_on(session) if self._events_on is not None else None
        return {"workspace_id": self._workspace_id, "on": on}

    def recent(self, version: str | None = None) -> list[SavedVersion]:
        """The versions kept, newest first; with `version`, only those with that knowledge id."""
        query = for_workspace(
            select(KnowledgeVersion), KnowledgeVersion, self._workspace_id
        ).order_by(KnowledgeVersion.id.desc())
        if version is not None:
            query = query.where(KnowledgeVersion.version == version)
        with self._sessions() as session:
            return [_saved(row) for row in session.scalars(query)]

    def get(self, id: int) -> SavedVersion | None:
        with self._sessions() as session:
            row = get_in_workspace(session, KnowledgeVersion, id, self._workspace_id)
            return _saved(row) if row is not None else None


def _saved(row: KnowledgeVersion) -> SavedVersion:
    return SavedVersion(
        id=row.id,
        version=row.version,
        went_live_at=row.went_live_at,
        how=row.how,
        changed=list(row.changed),
        files=dict(row.files),
        commit=row.commit,
    )
