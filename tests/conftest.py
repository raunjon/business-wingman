from datetime import UTC, datetime

import pytest

from wingman_leads.db.base import Base, make_engine, make_session_factory


@pytest.fixture
def session():
    """A session on a fresh in-memory SQLite database with every table created."""
    engine = make_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        yield s
    engine.dispose()


@pytest.fixture
def now():
    return datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
