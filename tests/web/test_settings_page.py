import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from wingman_leads.assistant.drafter import FakeDrafter
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.core import automation
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.db.models import CategorySetting, Draft, Lead
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.notify.base import NullNotifier
from wingman_leads.settings import Settings
from wingman_leads.web.app import AppDeps, create_app

EVENTCO = Path(__file__).resolve().parents[2] / "examples" / "eventco"
PASSWORD = "correct horse"
NOW = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)


@pytest.fixture
def knowledge_dir(tmp_path) -> Path:
    folder = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, folder)
    return folder


@pytest.fixture
def holder(knowledge_dir) -> KnowledgeHolder:
    return KnowledgeHolder(knowledge_dir)


@pytest.fixture
def session_factory(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'wingman.db'}")
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def client(holder, session_factory) -> TestClient:
    settings = Settings(dashboard_password=PASSWORD, session_secret="test-secret", _env_file=None)
    deps = make_deps(settings, holder, session_factory)
    client = TestClient(create_app(deps, start_worker=False), follow_redirects=False)
    assert client.post("/login", data={"password": PASSWORD}).status_code == 303
    return client


def stored_mode(session_factory, category_id: str) -> str | None:
    with session_factory() as s:
        return s.scalar(
            select(CategorySetting.mode).where(CategorySetting.category_id == category_id)
        )


def add_decided_drafts(session_factory, category_id: str, *, sent: int, edited: int = 0) -> None:
    with session_factory() as s:
        lead = Lead(channel="simulator", external_id=f"lead-{category_id}", last_inbound_at=NOW)
        s.add(lead)
        s.flush()
        statuses = ["sent"] * sent + ["sent_edited"] * edited
        for i, status in enumerate(statuses):
            s.add(
                Draft(
                    lead_id=lead.id,
                    status=status,
                    categories=[category_id],
                    reply="Tickets are ₹1500.",
                    model="fake",
                    prompt_version="p1",
                    knowledge_version="k1",
                    covers_up_to_message_id=1,
                    created_at=NOW + timedelta(seconds=i),
                )
            )
        s.commit()


def make_deps(settings, holder, session_factory) -> AppDeps:
    return AppDeps(
        settings=settings,
        holder=holder,
        core=MessagingCore({"simulator": SimulatorChannel()}, lambda: 20),
        session_factory=session_factory,
        drafter=FakeDrafter([]),
        notifier=NullNotifier(),
    )


# ---------------------------------------------------------------- page


def test_settings_requires_login(holder, session_factory):
    settings = Settings(dashboard_password=PASSWORD, session_secret="s", _env_file=None)
    deps = make_deps(settings, holder, session_factory)
    anon = TestClient(create_app(deps, start_worker=False), follow_redirects=False)

    assert anon.get("/settings").status_code == 303
    assert anon.post("/settings/reload").status_code == 303
    response = anon.post("/settings/categories/price/mode", data={"mode": "auto"})
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert stored_mode(session_factory, "price") is None


def test_settings_lists_every_category_with_stats(client, holder, session_factory):
    add_decided_drafts(session_factory, "price", sent=3, edited=1)

    page = client.get("/settings")

    assert page.status_code == 200
    for category in holder.current.categories:
        assert f'id="category-{category.id}"' in page.text
    assert holder.current.version in page.text
    price_row = _row(page.text, "price")
    assert "4" in price_row  # decided
    assert "75%" in price_row  # unedited rate


def test_ready_category_shows_badge(client, session_factory):
    add_decided_drafts(session_factory, "price", sent=automation.MIN_DECIDED)

    page = client.get("/settings")

    assert "Ready for automatic" in _row(page.text, "price")
    assert "Ready for automatic" not in _row(page.text, "logistics")


def test_badge_uses_configured_thresholds(holder, session_factory):
    settings = Settings(
        dashboard_password=PASSWORD,
        session_secret="s",
        auto_ready_min_decided=automation.MIN_DECIDED + 10,
        _env_file=None,
    )
    deps = make_deps(settings, holder, session_factory)
    client = TestClient(create_app(deps, start_worker=False), follow_redirects=False)
    client.post("/login", data={"password": PASSWORD})
    add_decided_drafts(session_factory, "price", sent=automation.MIN_DECIDED)

    assert "Ready for automatic" not in _row(client.get("/settings").text, "price")


def test_sensitive_category_switch_is_disabled(client):
    row = _row(client.get("/settings").text, "safety")

    assert "Always a person" in row
    assert 'name="mode"' not in row
    assert "disabled" in row


# ---------------------------------------------------------------- mode switch


def test_switch_changes_the_mode(client, session_factory):
    response = client.post("/settings/categories/price/mode", data={"mode": "auto"})

    assert response.status_code == 303
    assert response.headers["location"] == "/settings"
    assert stored_mode(session_factory, "price") == "auto"
    assert "Automatic" in _row(client.get("/settings").text, "price")

    client.post("/settings/categories/price/mode", data={"mode": "approval"})
    assert stored_mode(session_factory, "price") == "approval"


def test_sensitive_category_cannot_be_switched(client, session_factory):
    response = client.post("/settings/categories/safety/mode", data={"mode": "auto"})

    assert response.status_code == 400
    assert "always go to a person" in response.text
    assert stored_mode(session_factory, "safety") is None


@pytest.mark.parametrize(
    ("category_id", "mode"), [("no_such_category", "auto"), ("price", "sometimes")]
)
def test_bad_mode_request_changes_nothing(client, session_factory, category_id, mode):
    response = client.post(f"/settings/categories/{category_id}/mode", data={"mode": mode})

    assert response.status_code == 400
    assert stored_mode(session_factory, category_id) is None


# ---------------------------------------------------------------- reload


def test_reload_with_broken_file_shows_errors_and_keeps_version(client, holder, knowledge_dir):
    old_version = holder.current.version
    (knowledge_dir / "categories.yaml").write_text("- id: price\n  sensitive: maybe\n")

    response = client.post("/settings/reload")

    assert response.status_code == 422
    assert "Reload failed" in response.text
    assert "categories.yaml" in response.text
    assert holder.current.version == old_version
    assert old_version in response.text
    assert client.get("/healthz").json()["knowledge_version"] == old_version


def test_reload_with_valid_edit_shows_new_version(client, holder, knowledge_dir):
    old_version = holder.current.version
    business = knowledge_dir / "business.md"
    business.write_text(business.read_text() + "\nWe also run a monthly book club.\n")

    response = client.post("/settings/reload")

    assert response.status_code == 200
    assert holder.current.version != old_version
    assert f"Reloaded: version {holder.current.version}" in response.text
    assert client.get("/healthz").json()["knowledge_version"] == holder.current.version


def _row(html: str, category_id: str) -> str:
    start = html.index(f'id="category-{category_id}"')
    return html[start : html.index("</tr>", start)]
