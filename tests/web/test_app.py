from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from wingman_leads.assistant.drafter import FakeDrafter
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.db.base import Base, make_session_factory
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.notify.base import NullNotifier
from wingman_leads.settings import Settings
from wingman_leads.web.app import AppDeps, create_app

EVENTCO = Path(__file__).resolve().parents[2] / "examples" / "eventco"
PASSWORD = "correct horse"


def make_deps(settings: Settings, holder: KnowledgeHolder) -> AppDeps:
    # One shared in-memory database for every request (each new connection would be empty).
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return AppDeps(
        settings=settings,
        holder=holder,
        core=MessagingCore({"simulator": SimulatorChannel()}, lambda: 20),
        session_factory=make_session_factory(engine),
        drafter=FakeDrafter([]),
        notifier=NullNotifier(),
    )


@pytest.fixture
def holder() -> KnowledgeHolder:
    return KnowledgeHolder(EVENTCO)


@pytest.fixture
def client(holder) -> TestClient:
    settings = Settings(
        dashboard_password=PASSWORD,
        session_secret="test-secret",
        _env_file=None,
    )
    app = create_app(make_deps(settings, holder), start_worker=False)
    return TestClient(app, follow_redirects=False)


def login(client: TestClient, password: str = PASSWORD):
    return client.post("/login", data={"password": password})


def test_requires_login(client):
    response = client.get("/")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_htmx_request_without_login_is_sent_to_login(client):
    response = client.get("/", headers={"HX-Request": "true"})

    assert response.status_code == 401
    assert response.headers["HX-Redirect"] == "/login"


def test_login_page_is_public(client):
    response = client.get("/login")

    assert response.status_code == 200
    assert 'name="password"' in response.text
    assert 'name="viewport"' in response.text


def test_login_wrong_password(client):
    response = login(client, "wrong")

    assert response.status_code == 401
    assert "Wrong password" in response.text
    assert client.get("/").status_code == 303


def test_login_empty_password_rejected(client):
    response = client.post("/login", data={"password": ""})

    assert response.status_code == 401
    assert client.get("/").status_code == 303


def test_login_right_password_reaches_dashboard(client):
    response = login(client)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert "/static/htmx.min.js" in dashboard.text
    assert "Log out" in client.get("/settings").text


def test_logout_ends_the_session(client):
    login(client)

    response = client.post("/logout")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert client.get("/").status_code == 303


def test_session_cookie_is_signed(client):
    login(client)
    cookie = client.cookies.get("wingman_session")
    assert cookie

    client.cookies.clear()
    client.cookies.set("wingman_session", cookie[:-4] + "AAAA")

    assert client.get("/").status_code == 303


def test_healthz_public(client, holder):
    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "knowledge_version": holder.current.version}


def test_static_files_public(client):
    assert client.get("/static/htmx.min.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200


def test_empty_configured_password_lets_nobody_in(holder):
    settings = Settings(dashboard_password="", session_secret="s", _env_file=None)
    app = create_app(make_deps(settings, holder), start_worker=False)
    client = TestClient(app, follow_redirects=False)

    assert client.post("/login", data={"password": ""}).status_code == 401
    assert client.get("/").status_code == 303


@pytest.mark.parametrize("secret", ["", "   "])
def test_empty_session_secret_refuses_to_start(holder, secret):
    settings = Settings(dashboard_password=PASSWORD, session_secret=secret, _env_file=None)

    with pytest.raises(ValueError, match="SESSION_SECRET"):
        create_app(make_deps(settings, holder), start_worker=False)
