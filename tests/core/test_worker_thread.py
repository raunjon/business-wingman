"""The background worker: one pass per interval over `process_due`, stopping cleanly."""

import logging
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from wingman_leads.assistant.drafter import FakeDrafter
from wingman_leads.assistant.schema import DraftResult
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.core.worker import WorkerThread
from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.db.models import Draft, Lead
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.notify.base import NullNotifier
from wingman_leads.settings import Settings
from wingman_leads.web.app import AppDeps, create_app

EVENTCO = Path(__file__).resolve().parents[2] / "examples" / "eventco"
DEBOUNCE = 20
RECEIVED = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
SECRET_TEXT = "my number is 98765 43210, how much is the mixer?"


def result() -> DraftResult:
    return DraftResult(
        categories=["price"],
        reply="The Saturday Mixer is ₹1500, one drink included.",
        citations=["offering:ev1"],
        confidence="high",
        needs_human=False,
        needs_human_reason="",
        language="en",
    )


class RaisingDrafter:
    def draft(self, *args, **kwargs):
        raise RuntimeError("boom")


def make_deps(db_url: str, drafter=None, *, interval: float = 0.05, clock=None) -> AppDeps:
    """A fresh set of deps on the database at `db_url`, as a (re)started process would build."""
    engine = make_engine(db_url)
    Base.metadata.create_all(engine)
    settings = Settings(
        dashboard_password="pw",
        session_secret="test",
        worker_interval_seconds=interval,
        _env_file=None,
    )
    return AppDeps(
        settings=settings,
        holder=KnowledgeHolder(EVENTCO),
        core=MessagingCore({"simulator": SimulatorChannel()}, lambda: DEBOUNCE),
        session_factory=make_session_factory(engine),
        drafter=drafter if drafter is not None else FakeDrafter([result()]),
        notifier=NullNotifier(),
        clock=clock or (lambda: RECEIVED + timedelta(seconds=DEBOUNCE + 1)),
    )


def receive(deps: AppDeps, body: str = "How much is the Saturday mixer?") -> int:
    with deps.session_factory() as session:
        r = deps.core.receive_inbound(
            session,
            channel="simulator",
            external_lead_id="lead-1",
            external_message_id="lead-1-m1",
            kind="text",
            body=body,
            received_at=RECEIVED,
            display_name="Asha",
        )
        session.commit()
        return r.lead_id


def drafts(deps: AppDeps) -> list[Draft]:
    with deps.session_factory() as session:
        return list(session.scalars(select(Draft)))


def test_due_lead_processed_after_restart(tmp_path):
    """Review Focus 5: a message received before a restart is still drafted after it."""
    url = f"sqlite:///{tmp_path / 'wingman.db'}"
    before = make_deps(url)
    receive(before)
    del before  # the process stops before the debounce ends

    after = make_deps(url)
    created = WorkerThread(after, interval=1).run_once(now=RECEIVED + timedelta(seconds=21))

    assert len(created) == 1
    assert [d.id for d in drafts(after)] == created


def test_run_once_survives_drafter_exception(tmp_path):
    deps = make_deps(f"sqlite:///{tmp_path / 'wingman.db'}", RaisingDrafter())
    lead_id = receive(deps)

    created = WorkerThread(deps, interval=1).run_once(now=RECEIVED + timedelta(seconds=21))

    assert len(created) == 1
    (draft,) = drafts(deps)
    assert draft.needs_human and draft.status == "pending"
    with deps.session_factory() as session:
        lead = session.get(Lead, lead_id)
        assert lead.draft_due_at is None and lead.draft_claimed_at is None


def test_run_once_survives_a_failing_pass_and_logs_no_message_text(tmp_path, caplog):
    deps = make_deps(f"sqlite:///{tmp_path / 'wingman.db'}")

    def broken_factory():
        raise RuntimeError(SECRET_TEXT)

    deps = replace(deps, session_factory=broken_factory)
    with caplog.at_level(logging.ERROR, logger="wingman_leads.core.worker"):
        created = WorkerThread(deps, interval=1).run_once(now=RECEIVED)

    assert created == []
    assert "RuntimeError" in caplog.text
    assert "98765" not in caplog.text
    assert "mixer" not in caplog.text


def test_thread_processes_a_due_lead_and_stops_on_signal(tmp_path):
    deps = make_deps(f"sqlite:///{tmp_path / 'wingman.db'}")
    receive(deps)
    worker = WorkerThread(deps, interval=0.05)

    worker.start()
    deadline = time.monotonic() + 5
    while not drafts(deps) and time.monotonic() < deadline:
        time.sleep(0.02)
    worker.stop()

    assert len(drafts(deps)) == 1
    assert not worker.is_alive()


def test_stop_does_not_wait_for_the_interval(tmp_path):
    deps = make_deps(f"sqlite:///{tmp_path / 'wingman.db'}")
    worker = WorkerThread(deps, interval=60)
    worker.start()

    started = time.monotonic()
    worker.stop(timeout=5)

    assert not worker.is_alive()
    assert time.monotonic() - started < 2


def test_lifespan_starts_and_stops_worker(tmp_path):
    deps = make_deps(f"sqlite:///{tmp_path / 'wingman.db'}")
    app = create_app(deps)

    with TestClient(app):
        worker = app.state.worker
        assert worker.is_alive()
    assert not worker.is_alive()


def test_no_worker_when_disabled(tmp_path):
    deps = make_deps(f"sqlite:///{tmp_path / 'wingman.db'}")
    app = create_app(deps, start_worker=False)

    with TestClient(app):
        assert app.state.worker is None
