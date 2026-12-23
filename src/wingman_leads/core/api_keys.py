"""API keys and the usage log (BW-84).

Each system that calls the API has its own key, made and revoked on the Settings page without a
restart. Only the SHA-256 of a key's secret is stored: the secret is shown once, when the key is
made. `WINGMAN_API_KEY` from `.env` is kept as a key named "from .env", so setups from before
keys still work; changing or removing it in `.env` revokes the old one at the next start.

Every `/api/` call made with a key is one `api_calls` row: the route's pattern (never the raw
path, which can carry a phone number), the method, the status, how long it took and when. Rows
are written with the engine directly, not an ORM session, so a call doesn't wake every open
page's live stream. The worker deletes rows older than `RETENTION_DAYS`.
"""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import Engine, case, delete, func, insert, or_, select, update
from sqlalchemy.orm import Session

from wingman_leads.db.models import ApiCall, ApiKey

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
    """The key a request was made with, for recording what it does."""

    id: int
    name: str


@dataclass(frozen=True)
class UsageDay:
    day: date
    key_id: int
    key_name: str
    calls: int
    errors: int


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _hint(secret: str) -> str:
    return f"{secret[: len(SECRET_PREFIX) + 4]}…"


def create(session: Session, name: str, now: datetime) -> tuple[ApiKey, str]:
    """A new key named `name`, and its secret: the only time the secret is known."""
    name = " ".join(name.split())
    if not name:
        raise ValueError("Give the key a name, such as the system that will use it.")
    if len(name) > NAME_MAX:
        raise ValueError(f"A key's name can be at most {NAME_MAX} characters.")
    secret = SECRET_PREFIX + secrets.token_urlsafe(32)
    key = ApiKey(
        name=name,
        source="dashboard",
        secret_hash=hash_secret(secret),
        hint=_hint(secret),
        created_at=now,
    )
    session.add(key)
    session.commit()
    return key, secret


def revoke(session: Session, key_id: int, now: datetime) -> ApiKey | None:
    """Revoke the key at once; None if there is no such key. Revoking twice keeps the first
    time."""
    key = session.get(ApiKey, key_id)
    if key is None:
        return None
    if key.revoked_at is None:
        key.revoked_at = now
        session.commit()
    return key


def all_keys(session: Session) -> list[ApiKey]:
    """Every key, live ones first, then newest first."""
    return list(
        session.scalars(select(ApiKey).order_by(ApiKey.revoked_at.is_not(None), ApiKey.id.desc()))
    )


def find(session: Session, secret: str) -> Caller | None:
    """The live key with this secret, or None."""
    if not secret:
        return None
    row = session.execute(
        select(ApiKey.id, ApiKey.name).where(
            ApiKey.secret_hash == hash_secret(secret), ApiKey.revoked_at.is_(None)
        )
    ).first()
    return Caller(row.id, row.name) if row else None


def sync_env_key(session: Session, secret: str | None, now: datetime) -> None:
    """Keep `WINGMAN_API_KEY` as the key "from .env". A key from an earlier `.env` value (or
    from `.env` when it no longer sets one) is revoked; one the owner revoked stays revoked."""
    wanted = hash_secret(secret) if secret else None
    for key in session.scalars(select(ApiKey).where(ApiKey.source == "env")):
        if key.secret_hash != wanted and key.revoked_at is None:
            key.revoked_at = now
    if wanted is not None:
        known = session.scalar(select(ApiKey).where(ApiKey.secret_hash == wanted))
        if known is None:
            session.add(
                ApiKey(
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
) -> None:
    """One usage row, and the key's last use moved to `at` unless a later call already set it
    (one conditional update, so two calls at once never lose the later time)."""
    with engine.begin() as connection:
        connection.execute(
            insert(ApiCall).values(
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
            update(ApiKey)
            .where(ApiKey.id == key_id)
            .where(or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at < at))
            .values(last_used_at=at)
        )


def prune(session: Session, now: datetime) -> int:
    """Delete usage rows older than `RETENTION_DAYS`; how many went."""
    gone = session.execute(
        delete(ApiCall).where(ApiCall.at < now - timedelta(days=RETENTION_DAYS))
    ).rowcount
    session.commit()
    return gone or 0


def usage(session: Session, start: date, end: date, key_id: int | None = None) -> list[UsageDay]:
    """Calls and errors (status 400 and above) per key per day from `start` to `end`, both
    included; newest day first, then by key."""
    errors = func.sum(case((ApiCall.status >= 400, 1), else_=0))
    query = (
        select(ApiCall.day, ApiKey.id, ApiKey.name, func.count(), errors)
        .join(ApiKey, ApiKey.id == ApiCall.api_key_id)
        .where(ApiCall.day >= start, ApiCall.day <= end)
        .group_by(ApiCall.day, ApiKey.id, ApiKey.name)
        .order_by(ApiCall.day.desc(), ApiKey.id)
    )
    if key_id is not None:
        query = query.where(ApiCall.api_key_id == key_id)
    return [
        UsageDay(day=day, key_id=kid, key_name=name, calls=int(calls), errors=int(errs or 0))
        for day, kid, name, calls, errs in session.execute(query)
    ]
