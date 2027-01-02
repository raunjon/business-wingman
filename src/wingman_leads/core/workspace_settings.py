"""Each workspace's own settings (BW-120): stored in the database, secrets encrypted.

The settings are `settings.WorkspaceFields`. A workspace's stored values are `workspace_settings`
rows, one a setting; `resolve` turns them into a `ResolvedSettings`, checked by `.env`'s own rules.
For the default workspace a setting that isn't stored falls back to `.env`, so a Wingman that never
stores one behaves as before; for any other workspace it is simply unset, and nothing of the
host's reaches it.

**A change applies without a restart, in two ways:**

- Code that reads a setting per request or per pass calls `current()` (the default workspace,
  kept in memory) or `resolve(session, workspace_id)` each time, and never keeps the answer.
- What is built from settings and kept (channels, the Claude client, the notifier) is rebuilt by a
  listener given to `on_change`, called after the commit with the workspace and the names of the
  settings that changed. `web/app.py` registers the default workspace's.

Wingman runs as one process, so memory and listeners see every change made through `save`; a
separate CLI command reads the values when it starts.

Secrets are decrypted only into a `ResolvedSettings`, whose repr hides them. What is shown of one
(in `settings_changes` and the `settings.changed` event) is its hint.
"""

import logging
import threading
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from pydantic import SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.core import settings_changes
from wingman_leads.core.secrets import SecretBox, SecretsKeyError, hint
from wingman_leads.core.settings_changes import Who
from wingman_leads.db.models import IntegrationSetting, WorkspaceSetting
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.drafts import leave_repo, repo_source
from wingman_leads.settings import ResolvedSettings, Settings, WorkspaceFields

log = logging.getLogger(__name__)

NAMES = frozenset(WorkspaceFields.model_fields)
SECRETS = frozenset(
    name
    for name, field in WorkspaceFields.model_fields.items()
    if field.annotation == SecretStr | None
) | {"ntfy_topic"}
# Blank is a value for these (the repo's root, no labels); for any other it clears the setting.
_MAY_BE_BLANK = frozenset({"knowledge_path", "knowledge_pr_labels"})

_SOURCE = ("knowledge_repo", "knowledge_branch", "knowledge_path")
_DEFAULTS = dict((name, WorkspaceFields.model_fields[name].default) for name in _SOURCE)

NOT_ITS_FOLDER = (
    "KNOWLEDGE_DIR is only the default workspace's: this workspace's folder is the one named after "
    "its slug under the host's KNOWLEDGE_ROOT"
)

Listener = Callable[[int, frozenset[str]], None]


class InvalidSettings(ValueError):
    """Settings that don't pass: `errors` says why, naming settings and never a secret."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


class WorkspaceSettings:
    def __init__(self, env: Settings):
        # `.env`'s values for the default workspace, as already checked.
        self._env = {name: getattr(env, name) for name in NAMES}
        self._box = SecretBox(env.wingman_secrets_key)
        # Until `load`, only `.env`.
        self._current = _build(self._env)
        self._stored_names: frozenset[str] = frozenset()
        self._listeners: list[Listener] = []
        # Reentrant, for `changing`.
        self._lock = threading.RLock()

    def load(self, factory: sessionmaker[Session]) -> "WorkspaceSettings":
        """Read the default workspace's stored settings, once the tables exist. Returns itself.
        Raises `SecretsKeyError` when any workspace's stored secret can't be read (Wingman must
        not start then), and `InvalidSettings` when the default's don't fit `.env` any more."""
        with factory() as session:
            self._check_key(session)
            stored = self._stored(session, DEFAULT_WORKSPACE_ID)
            repo = stored.get("knowledge_repo", self._env["knowledge_repo"])
            # Saves are refused; `.env` can still name a repo a workspace took first.
            if repo and self._repo_user(session, repo, but=DEFAULT_WORKSPACE_ID) is not None:
                log.error("KNOWLEDGE_REPO is another workspace's repo too: give each its own")
        before, self._current = self._current, _build({**self._env, **stored})
        self._stored_names = frozenset(stored)
        changed = {n for n in NAMES if getattr(before, n) != getattr(self._current, n)}
        if "anthropic_api_key" in stored:
            # Its own key from now on, even when it is the same as the host's.
            changed.add("anthropic_api_key")
        if changed:
            self._tell(DEFAULT_WORKSPACE_ID, frozenset(changed))
        return self

    def current(self) -> ResolvedSettings:
        """The default workspace's settings now, from memory."""
        return self._current

    @property
    def stored_names(self) -> frozenset[str]:
        """The default workspace's settings that are stored, so don't come from `.env`."""
        return self._stored_names

    def resolve(self, session: Session, workspace_id: int) -> ResolvedSettings:
        """`workspace_id`'s settings as stored now, over `.env` for the default workspace only."""
        return self._resolved(workspace_id, self._stored(session, workspace_id))

    def others_repos(self, session: Session) -> list[tuple[int, ResolvedSettings]]:
        """The settings of each workspace but the default whose knowledge repo has a webhook
        secret, so a GitHub delivery can be matched to one. About no single workspace; one whose
        settings can't be read is left out, so it doesn't stop the others' deliveries."""
        found = []
        for workspace_id in sorted(_workspaces_with_settings(session)):
            if workspace_id == DEFAULT_WORKSPACE_ID:
                continue
            names = {row.name for row in _rows(session, workspace_id)}
            if not {"knowledge_repo", "knowledge_webhook_secret"} <= names:
                continue
            try:
                found.append((workspace_id, self.resolve(session, workspace_id)))
            except (InvalidSettings, SecretsKeyError) as error:
                log.error("workspace %d: settings not read: %s", workspace_id, type(error).__name__)
        return found

    def on_change(self, listener: Listener) -> None:
        """Call `listener(workspace_id, names)` after each change is committed."""
        self._listeners.append(listener)

    def shown(self, session: Session, workspace_id: int) -> dict[str, str]:
        """What `workspace_id` has stored, by name, as may be shown: a secret as its hint."""
        return {
            row.name: (row.hint or "set") if row.name in SECRETS else row.value
            for row in sorted(_rows(session, workspace_id), key=lambda r: r.name)
            if row.name in NAMES
        }

    def changing(self) -> threading.RLock:
        """The lock `save` takes, for a caller that writes something else in the same commit
        first: taken before that write, so it never waits here holding the database's."""
        return self._lock

    def save(
        self,
        session: Session,
        workspace_id: int,
        changes: Mapping[str, Any],
        *,
        who: Who,
        now: datetime,
    ) -> ResolvedSettings:
        """Change some of a workspace's settings and commit, with a `settings_changes` row and a
        `settings.changed` event in the same commit. A setting not named in `changes` stays as it
        is (a caller can't send back a secret it was never shown); None or blank clears one.

        The workspace's settings are checked as a whole, with the changes made: `InvalidSettings`
        when they don't pass, and then nothing is written."""
        with self._lock:
            try:
                resolved, changed = self._write(session, workspace_id, changes, who, now)
                session.commit()
            except Exception:
                session.rollback()
                raise
            if changed and workspace_id == DEFAULT_WORKSPACE_ID:
                self._current = resolved
                self._stored_names = frozenset(r.name for r in _rows(session, workspace_id))
            if changed:
                self._tell(workspace_id, changed)
        return resolved

    def _write(
        self, session: Session, workspace_id: int, changes: Mapping[str, Any], who: Who, now
    ) -> tuple[ResolvedSettings, frozenset[str]]:
        unknown = sorted(set(changes) - NAMES)
        if unknown:
            raise InvalidSettings([f"{name} is not a workspace's setting" for name in unknown])
        rows = {row.name: row for row in _rows(session, workspace_id) if row.name in NAMES}
        before = {name: self._value(row) for name, row in rows.items()}

        given = {name: _given(name, value) for name, value in changes.items()}
        wanted = {n: v for n, v in {**before, **given}.items() if v is not None}
        resolved = self._resolved(workspace_id, wanted)
        if workspace_id != DEFAULT_WORKSPACE_ID and given.get("knowledge_dir") is not None:
            raise InvalidSettings([NOT_ITS_FOLDER])
        # Kept as the rules left them (trimmed, say).
        after = {n: _text(getattr(resolved, n)) if n in wanted else None for n in given}
        changed = frozenset(n for n, value in after.items() if value != before.get(n))
        if not changed:
            return resolved, changed
        if "knowledge_repo" in changed and resolved.knowledge_repo is not None:
            self._check_repo_is_free(session, workspace_id, resolved.knowledge_repo)
        if not self._box.has_key and any(n in SECRETS and after[n] is not None for n in changed):
            raise InvalidSettings(
                ["WINGMAN_SECRETS_KEY is not set in the environment, so no secret can be stored"]
            )

        for name in changed:
            value, row = after[name], rows.get(name)
            if value is None:
                session.delete(row)
                continue
            if row is None:
                row = WorkspaceSetting(workspace_id=workspace_id, name=name)
                session.add(row)
            secret = name in SECRETS
            row.value = self._box.seal(value) if secret else value
            row.hint = hint(value) if secret else None
            row.changed_at = now
            row.changed_by = who.by

        names = sorted(changed)
        # By the settings as changed, not those in memory: the change that turns events on
        # is itself one. Another workspace's goes to its own system only, never the host's.
        on = resolved.events_configured or _events_set_over_api(session, workspace_id)
        settings_changes.record(
            session,
            "workspace",
            None,
            {name: _shown(name, before.get(name)) for name in names},
            {name: _shown(name, after[name]) for name in names},
            who,
            now,
            workspace_id=workspace_id,
            events_on=on,
        )
        # From the values as stored: settings saved under older rules may not resolve any more.
        env = self._env if workspace_id == DEFAULT_WORKSPACE_ID else _DEFAULTS
        was = [before.get(name, env[name]) for name in _SOURCE]
        if repo_source(*was) != repo_source(*(getattr(resolved, name) for name in _SOURCE)):
            leave_repo(session, workspace_id, now, lambda _: on)
        return resolved, changed

    def _check_repo_is_free(self, session: Session, workspace_id: int, repo: str) -> None:
        """One repo, one workspace: two on it would each open pull requests on the same branches,
        and a webhook delivery couldn't be told apart (BW-122)."""
        if self._repo_user(session, repo, but=workspace_id) is not None:
            raise InvalidSettings([f"KNOWLEDGE_REPO: {repo} is already another workspace's"])

    def _repo_user(self, session: Session, repo: str, but: int) -> int | None:
        """A workspace other than `but` whose knowledge comes from `repo`. Like `_check_key`, it
        is about no single workspace."""
        for other in sorted({DEFAULT_WORKSPACE_ID, *_workspaces_with_settings(session)} - {but}):
            env = self._env["knowledge_repo"] if other == DEFAULT_WORKSPACE_ID else None
            stored = {row.name: row.value for row in _rows(session, other)}
            if _repo_key(stored.get("knowledge_repo", env)) == _repo_key(repo):
                return other
        return None

    def _resolved(self, workspace_id: int, stored: Mapping[str, str]) -> ResolvedSettings:
        env = self._env if workspace_id == DEFAULT_WORKSPACE_ID else {}
        return _build({**env, **stored})

    def _stored(self, session: Session, workspace_id: int) -> dict[str, str]:
        # A name this version no longer has (kept by a newer one, before a rollback) is skipped.
        return {r.name: self._value(r) for r in _rows(session, workspace_id) if r.name in NAMES}

    def _value(self, row: WorkspaceSetting) -> str:
        return self._box.open(row.value) if row.name in SECRETS else row.value

    def _check_key(self, session: Session) -> None:
        """Every workspace's secrets, so a missing or wrong key stops the start and isn't found
        when a lead writes. The one query here that is about no single workspace."""
        for workspace_id in _workspaces_with_settings(session):
            self._stored(session, workspace_id)

    def _tell(self, workspace_id: int, names: frozenset[str]) -> None:
        for listener in self._listeners:
            try:
                listener(workspace_id, names)
            except Exception as error:
                # The change is saved; only the type, as an error's text could quote a value.
                log.error("applying changed settings failed: %s", type(error).__name__)


def _rows(session: Session, workspace_id: int) -> list[WorkspaceSetting]:
    query = for_workspace(select(WorkspaceSetting), WorkspaceSetting, workspace_id)
    return list(session.scalars(query.execution_options(populate_existing=True)))


def _repo_key(repo: str | None) -> str:
    """GitHub's names ignore case."""
    return (repo or "").lower()


def _events_set_over_api(session: Session, workspace_id: int) -> bool:
    """`PUT /api/integration` gave an address for events, which wins over these settings."""
    row = session.scalar(
        for_workspace(select(IntegrationSetting), IntegrationSetting, workspace_id)
    )
    return row is not None and bool(row.events_url and row.events_secret)


def _workspaces_with_settings(session: Session) -> list[int]:
    table = WorkspaceSetting.__table__
    return list(session.scalars(select(table.c.workspace_id).distinct()))


def _build(values: Mapping[str, Any]) -> ResolvedSettings:
    try:
        return ResolvedSettings(**values)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False, include_context=False)
    raise InvalidSettings([_message(e) for e in errors])


def _message(error: Mapping[str, Any]) -> str:
    text = error["msg"].removeprefix("Value error, ")
    name = str(error["loc"][0]).upper() if error["loc"] else ""
    # Many of the rules' messages name the setting already.
    return text if not name or name in text else f"{name}: {text}"


def _given(name: str, value: Any) -> Any:
    """A value as a caller gave it: None when that clears the setting."""
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    if isinstance(value, str) and not value.strip():
        return "" if name in _MAY_BE_BLANK else None
    return value


def _text(value: Any) -> str | None:
    if value is None:
        return None
    return value.get_secret_value() if isinstance(value, SecretStr) else str(value)


def _shown(name: str, value: str | None) -> str | None:
    return hint(value) if value is not None and name in SECRETS else value
