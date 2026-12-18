from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.settings import Settings
from wingman_leads.web.app import AppDeps, create_app

EVENTCO = Path(__file__).resolve().parents[2] / "examples" / "eventco"
PASSWORD = "correct horse"


@pytest.fixture
def holder() -> KnowledgeHolder:
    return KnowledgeHolder(EVENTCO)


@pytest.fixture
def session_factory(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'wingman.db'}")
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def client(holder, session_factory) -> TestClient:
    settings = Settings(
        dashboard_password=PASSWORD,
        session_secret="test-secret",
        _env_file=None,
    )
    app = create_app(
        AppDeps(settings=settings, holder=holder, session_factory=session_factory),
        start_worker=False,
    )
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
    assert "Log out" in dashboard.text
    assert "/static/htmx.min.js" in dashboard.text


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


def test_empty_configured_password_lets_nobody_in(holder, session_factory):
    settings = Settings(dashboard_password="", session_secret="s", _env_file=None)
    app = create_app(
        AppDeps(settings=settings, holder=holder, session_factory=session_factory),
        start_worker=False,
    )
    client = TestClient(app, follow_redirects=False)

    assert client.post("/login", data={"password": ""}).status_code == 401
    assert client.get("/").status_code == 303


@pytest.mark.parametrize("secret", ["", "   "])
def test_empty_session_secret_refuses_to_start(holder, session_factory, secret):
    settings = Settings(dashboard_password=PASSWORD, session_secret=secret, _env_file=None)

    with pytest.raises(ValueError, match="SESSION_SECRET"):
        create_app(
            AppDeps(settings=settings, holder=holder, session_factory=session_factory),
            start_worker=False,
        )
