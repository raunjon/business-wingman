"""Copy a Wingman database, for a PR preview that starts from staging's data.

The copy is a consistent snapshot made with SQLite's backup API while the source stays in use;
the source is opened read-only and never written. The copy is then a file of its own: the
preview's migrations, worker and drafts touch only it.

What the source's own system set over the API (where replies and events go, and their secrets:
`integration_settings`, BW-129) is removed from the copy, so a preview never posts to that
system or signs with its secrets.
"""

import os
import sqlite3
from pathlib import Path

from alembic.script import ScriptDirectory

from wingman_leads.db.migrate import MIGRATIONS


class CopySkipped(Exception):
    """Nothing was copied, for a reason the caller can live with (the preview starts empty)."""


def copy_database(source: Path, target: Path) -> str:
    """Copy the SQLite database at `source` to `target`; returns its schema revision.

    Skipped (CopySkipped) when there is no source, when `target` already holds a database (a
    preview's own data is never overwritten), or when the source's schema is one this build's
    migrations don't know, as when staging has a migration a branch behind master lacks.
    """
    if not source.is_file():
        raise CopySkipped(f"there's no database at {source}")
    if target.exists() and target.stat().st_size > 0:
        raise CopySkipped(f"{target} already has a database")

    with _read_only(source) as from_db:
        revision = _revision(from_db, source)
        known = {script.revision for script in ScriptDirectory(str(MIGRATIONS)).walk_revisions()}
        if revision not in known:
            raise CopySkipped(
                f"{source} is at schema revision {revision}, which this build doesn't know"
                " (the branch is probably behind master)"
            )
        # Written beside the target and moved into place, so a failed copy leaves no half file.
        partial = target.with_name(target.name + ".copying")
        partial.unlink(missing_ok=True)
        try:
            to_db = sqlite3.connect(partial)
            try:
                from_db.backup(to_db)
                _drop_integration(to_db)
            finally:
                to_db.close()
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
    return revision


def _drop_integration(db: sqlite3.Connection) -> None:
    """Clears the copied integration settings (a source from before 0034 has no such table)."""
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'integration_settings'"
    ).fetchone():
        db.execute("DELETE FROM integration_settings")
        db.commit()


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def _revision(db: sqlite3.Connection, path: Path) -> str:
    try:
        row = db.execute("SELECT version_num FROM alembic_version").fetchone()
    except sqlite3.DatabaseError:
        row = None
    if row is None:
        raise CopySkipped(f"{path} is not a Wingman database (it has no schema revision)")
    return row[0]
