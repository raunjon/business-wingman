"""Engine, sessions and the declarative base shared by every model."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import DateTime, Engine, MetaData, create_engine, event, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import TypeDecorator

# Fixed constraint names, so the hand-written migrations and the models agree on every dialect.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UTCDateTime(TypeDecorator[datetime]):
    """A timestamp that is always timezone-aware UTC in Python.

    Naive datetimes are refused on write, so a local time can never be stored by mistake.
    SQLite keeps no offset, so values are stored as UTC and marked UTC again on read.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        value = value.astimezone(UTC)
        return value.replace(tzinfo=None) if dialect.name == "sqlite" else value

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


def utcnow() -> datetime:
    return datetime.now(UTC)


def _ensure_sqlite_folder(url: str) -> None:
    """SQLite creates the database file but not its folder (e.g. the git-ignored `data/`)."""
    parsed = make_url(url)
    database = parsed.database
    if parsed.get_backend_name() != "sqlite" or not database or database == ":memory:":
        return
    if database.startswith("file:"):  # URI filenames are left to the caller
        return
    Path(database).parent.mkdir(parents=True, exist_ok=True)


def make_engine(url: str) -> Engine:
    _ensure_sqlite_folder(url)
    # Errors never quote the statement's values: they can be a lead's message or phone number,
    # and errors end up in the logs.
    engine = create_engine(url, hide_parameters=True)
    if engine.dialect.name == "sqlite":
        # SQLite ignores foreign keys unless asked, per connection.
        @event.listens_for(engine, "connect")
        def _enable_foreign_keys(dbapi_connection, _record):
            dbapi_connection.execute("PRAGMA foreign_keys=ON")
            # SQLite's own lower() only knows ASCII; search folds case with Python's instead.
            dbapi_connection.create_function(
                "wingman_casefold",
                1,
                lambda text: text.casefold() if isinstance(text, str) else text,
                deterministic=True,
            )

    return engine


def make_session_factory(
    engine: Engine, *, events: bool | Callable[[int, Session], bool] = False
) -> sessionmaker[Session]:
    """Sessions for `engine`. With `events`, every commit also writes its events for the
    business's own system (`core.events`); given a callable, for each workspace it answers True
    about at commit (`Integration.events_enabled`, so events set over the API start at once)."""
    factory = sessionmaker(engine, expire_on_commit=False)
    # A new message, signal or lead event marks the lead for the path's stages (BW-78).
    from wingman_leads.core.stages import watch as watch_stages  # the models import this module

    watch_stages(factory)
    if events:
        from wingman_leads.core.events import watch  # the models import this module

        watch(factory, None if events is True else events)
    return factory
