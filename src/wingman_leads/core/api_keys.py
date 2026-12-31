"""API keys and the usage log (BW-84).

Each system that calls the API has its own key, made and revoked on the Settings page without a
restart. Only the SHA-256 of a key's secret is stored: the secret is shown once, when the key is
made. `WINGMAN_API_KEY` from `.env` is kept as a key named "from .env", so setups from before
keys still work; changing or removing it in `.env` revokes the old one at the next start.

Every `/api/` call made with a key is one `api_calls` row: the route's pattern (never the raw
path, which can carry a phone number), the method, the status, how long it took and when. Rows
are written with the engine directly, not an ORM session, so a call doesn't wake every open
page's live stream. The worker deletes rows older than `RETENTION_DAYS`.

A key belongs to one workspace (BW-121) and opens nothing else: `find` says which, and that is the
only thing that picks the workspace of an API call. The key "from .env" is the default workspace's.
"""

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import Engine, case, delete, func, insert, or_, select, update
from sqlalchemy.orm import Session

from wingman_leads.core.claude_accounts import Paid
from wingman_leads.db.models import ApiCall, ApiKey, ClaudeCall, Workspace
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace

# Every secret made here starts with this, so a leaked one is easy to recognise.
SECRET_PREFIX = "wm_live_"
ENV_NAME = "from .env"
NAME_MAX = 60
RETENTION_DAYS = 90
# The usage view's default span, in days, today included.
USAGE_DAYS = 30
# A call that matched no route (a 404 for a path the API doesn't have).
NO_ROUTE = "(no route)"


@dataclass(frozen=True)
class Caller:
    """The key a request was made with: whose rows it may see, and for recording what it does."""

    id: int
    name: str
    workspace_id: int
    # Its workspace is suspended: the key is right, but opens nothing until that is resumed.
    suspended: bool = False


@dataclass
class UsageDay:
    """One key's day: its API calls, and the Claude spend it caused (BW-85). `key_id` None is
    Wingman itself, which makes no API calls."""

    day: date
    key_id: int | None
    key_name: str
    calls: int = 0
    errors: int = 0
    claude_calls: int = 0
    # Of the Claude calls at listed models; `unpriced` counts the others.
    cost_usd: float = 0.0
    unpriced: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    # The same Claude calls, by whose key paid (BW-125).
    own: Paid = field(default_factory=Paid)
    host: Paid = field(default_factory=Paid)


# The name of spend no API key caused.
WINGMAN = "Wingman itself"


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _hint(secret: str) -> str:
    return f"{secret[: len(SECRET_PREFIX) + 4]}…"


def create(session: Session, workspace_id: int, name: str, now: datetime) -> tuple[ApiKey, str]:
    """A new key of `workspace_id` named `name`, and its secret: the only time the secret is
    known. Commits."""
    key, secret = add(session, workspace_id, name, now)
    session.commit()
    return key, secret


def add(session: Session, workspace_id: int, name: str, now: datetime) -> tuple[ApiKey, str]:
    """`create`, left for the caller to commit with what else it writes."""
    name = " ".join(name.split())
    if not name:
        raise ValueError("Give the key a name, such as the system that will use it.")
    if len(name) > NAME_MAX:
        raise ValueError(f"A key's name can be at most {NAME_MAX} characters.")
    secret = SECRET_PREFIX + secrets.token_urlsafe(32)
    key = ApiKey(
        workspace_id=workspace_id,
        name=name,
        source="dashboard",
        secret_hash=hash_secret(secret),
        hint=_hint(secret),
        created_at=now,
    )
    session.add(key)
    session.flush()
    return key, secret


def revoke(session: Session, workspace_id: int, key_id: int, now: datetime) -> ApiKey | None:
    """Revoke the key at once; None if the workspace has no such key. Revoking twice keeps the
    first time."""
    key = get_in_workspace(session, ApiKey, key_id, workspace_id)
    if key is None:
        return None
    if key.revoked_at is None:
        key.revoked_at = now
        session.commit()
    return key


def all_keys(session: Session, workspace_id: int) -> list[ApiKey]:
    """Every key of the workspace, live ones first, then newest first."""
    return list(
        session.scalars(
            for_workspace(select(ApiKey), ApiKey, workspace_id).order_by(
                ApiKey.revoked_at.is_not(None), ApiKey.id.desc()
            )
        )
    )


def find(session: Session, secret: str) -> Caller | None:
    """The live key with this secret, in whichever workspace has it, or None. The one query here
    about no single workspace: it is what says which one the caller is in."""
    if not secret:
        return None
    keys, workspaces = ApiKey.__table__, Workspace.__table__
    row = session.execute(
        select(keys.c.id, keys.c.name, keys.c.workspace_id, workspaces.c.status)
        .select_from(keys.outerjoin(workspaces, workspaces.c.id == keys.c.workspace_id))
        .where(keys.c.secret_hash == hash_secret(secret), keys.c.revoked_at.is_(None))
    ).first()
    if row is None:
        return None
    return Caller(row.id, row.name, row.workspace_id, suspended=row.status == "suspended")


def sync_env_key(session: Session, secret: str | None, now: datetime) -> None:
    """Keep `WINGMAN_API_KEY` as the default workspace's key "from .env". A key from an earlier
    `.env` value (or from `.env` when it no longer sets one) is revoked; one the owner revoked
    stays revoked."""
    wanted = hash_secret(secret) if secret else None
    for key in session.scalars(
        for_workspace(select(ApiKey), ApiKey, DEFAULT_WORKSPACE_ID).where(ApiKey.source == "env")
    ):
        if key.secret_hash != wanted and key.revoked_at is None:
            key.revoked_at = now
    if wanted is not None:
        known = session.scalar(
            for_workspace(select(ApiKey), ApiKey, DEFAULT_WORKSPACE_ID).where(
                ApiKey.secret_hash == wanted
            )
        )
        if known is None:
            session.add(
                ApiKey(
                    workspace_id=DEFAULT_WORKSPACE_ID,
                    name=ENV_NAME,
                    source="env",
                    secret_hash=wanted,
                    # The .env value may not start with the prefix: show only its last 4.
                    hint=f"…{secret[-4:]}",
                    created_at=now,
                )
            )
    session.commit()


def record_call(
    engine: Engine,
    key_id: int,
    *,
    method: str,
    route: str | None,
    status: int,
    duration_ms: int,
    at: datetime,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> None:
    """One usage row in the key's workspace, and the key's last use moved to `at` unless a later
    call already set it (one conditional update, so two calls at once never lose the later
    time)."""
    with engine.begin() as connection:
        connection.execute(
            insert(ApiCall).values(
                workspace_id=workspace_id,
                api_key_id=key_id,
                method=method,
                route=(route or NO_ROUTE)[:200],
                status=status,
                duration_ms=duration_ms,
                at=at,
                day=at.date(),
            )
        )
        connection.execute(
            for_workspace(update(ApiKey), ApiKey, workspace_id)
            .where(ApiKey.id == key_id)
            .where(or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at < at))
            .values(last_used_at=at)
        )


def prune(session: Session, now: datetime) -> int:
    """Delete every workspace's usage rows older than `RETENTION_DAYS`; how many went."""
    gone = 0
    for workspace_id in {DEFAULT_WORKSPACE_ID, *session.scalars(select(Workspace.id))}:
        gone += session.execute(
            for_workspace(delete(ApiCall), ApiCall, workspace_id).where(
                ApiCall.at < now - timedelta(days=RETENTION_DAYS)
            )
        ).rowcount
    session.commit()
    return gone


def usage(
    session: Session, workspace_id: int, start: date, end: date, key_id: int | None = None
) -> list[UsageDay]:
    """The workspace's usage, per key per day from `start` to `end`, both included: API calls and
    errors (status 400 and above), and Claude calls, cost and tokens. Spend no key caused is under
    Wingman itself, left out when `key_id` picks one key. Newest day first, then by key (Wingman
    itself last)."""
    days: dict[tuple[date, int | None], UsageDay] = {}
    names = dict(
        session.execute(for_workspace(select(ApiKey.id, ApiKey.name), ApiKey, workspace_id)).all()
    )

    def row(day: date, kid: int | None) -> UsageDay:
        if (day, kid) not in days:
            days[(day, kid)] = UsageDay(day, kid, names.get(kid, WINGMAN) if kid else WINGMAN)
        return days[(day, kid)]

    errors = func.sum(case((ApiCall.status >= 400, 1), else_=0))
    api = (
        for_workspace(
            select(ApiCall.day, ApiCall.api_key_id, func.count(), errors),
            ApiCall,
            workspace_id,
        )
        .where(ApiCall.day >= start, ApiCall.day <= end)
        .group_by(ApiCall.day, ApiCall.api_key_id)
    )
    unpriced = func.sum(case((ClaudeCall.cost_usd.is_(None), 1), else_=0))
    claude = (
        for_workspace(
            select(
                ClaudeCall.day,
                ClaudeCall.api_key_id,
                ClaudeCall.paid_by,
                func.count(),
                func.sum(ClaudeCall.cost_usd),
                unpriced,
                func.sum(ClaudeCall.input_tokens),
                func.sum(ClaudeCall.output_tokens),
            ),
            ClaudeCall,
            workspace_id,
        )
        .where(ClaudeCall.day >= start, ClaudeCall.day <= end)
        .group_by(ClaudeCall.day, ClaudeCall.api_key_id, ClaudeCall.paid_by)
    )
    if key_id is not None:
        api = api.where(ApiCall.api_key_id == key_id)
        claude = claude.where(ClaudeCall.api_key_id == key_id)
    for day, kid, calls, errs in session.execute(api):
        item = row(day, kid)
        item.calls, item.errors = int(calls), int(errs or 0)
    for day, kid, paid_by, count, cost, missing, read, written in session.execute(claude):
        item = row(day, kid)
        paid = Paid(int(count), float(cost or 0), int(missing or 0))
        if paid_by == "own":
            item.own = paid
        else:
            item.host = paid
        item.claude_calls += paid.claude_calls
        item.cost_usd += paid.cost_usd
        item.unpriced += paid.unpriced
        item.input_tokens += int(read or 0)
        item.output_tokens += int(written or 0)
    return sorted(
        days.values(),
        key=lambda u: (-u.day.toordinal(), u.key_id is None, u.key_id or 0),
    )
