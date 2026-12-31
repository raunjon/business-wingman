"""The host's admin API (BW-121): making, changing, suspending and resuming workspaces, and their
keys, with a key that opens nothing else."""

import base64
import json

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from world import START, World

from wingman_leads.db.models import ApiCall, ApiKey, Event, SettingsChange, Workspace
from wingman_leads.settings import Settings
from wingman_leads.web.api import ADMIN_PREFIX, _openapi

ADMIN_KEY = "admin_test_0123456789abcdef0123456789abcdef"
ENV_KEY = "wk_test_0123456789abcdef0123456789abcdef"
SECRETS_KEY = base64.b64encode(b"k" * 32).decode()
RELAY_SECRET = "relay-secret-0123456789abcdef-tail"
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}
BASE = "/api/admin/workspaces"
ROUTES = [
    (method, path.replace("{slug}", "default").replace("{key_id}", "1"))
    for path, operations in _openapi()["paths"].items()
    if path.startswith(ADMIN_PREFIX)
    for method in operations
]


def make_world(tmp_path, **settings) -> World:
    world = World(tmp_path, api_key=ENV_KEY, events=True, settings=settings)
    with world.factory() as session:
        session.add(Workspace(id=1, slug="default", name="Default", status="active"))
        session.commit()
    return world


@pytest.fixture
def world(tmp_path):
    w = make_world(tmp_path, wingman_admin_key=ADMIN_KEY, wingman_secrets_key=SECRETS_KEY)
    yield w
    w.engine.dispose()


def admin(world: World, method: str, path: str = "", **kwargs):
    return world.client.request(method, BASE + path, headers=ADMIN, **kwargs)


def make(world: World, slug: str = "acme", **settings) -> dict:
    response = admin(
        world, "post", json={"slug": slug, "name": "Acme Events", "settings": settings}
    )
    assert response.status_code == 201, response.text
    return response.json()


def bearer(secret: str) -> dict:
    return {"Authorization": f"Bearer {secret}"}


def changes(world: World) -> list[tuple]:
    with world.factory() as session:
        found = session.scalars(select(SettingsChange).order_by(SettingsChange.id)).all()
        return [(c.workspace_id, c.setting, c.target, c.before, c.after, c.by) for c in found]


# ---------------------------------------------------------------- who gets in


def test_the_routes_are_these():
    assert len(ROUTES) == 9


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_only_the_admin_key_opens_the_admin_api(world, method, path):
    for headers in ({}, bearer(ENV_KEY), bearer("wrong"), {"Authorization": ADMIN_KEY}):
        refused = world.client.request(method, path, headers=headers, json={})
        assert refused.status_code == 401
        assert refused.json()["error"]["code"] == "unauthorized"
    world.login()  # a dashboard login doesn't either
    assert world.client.request(method, path, json={}).status_code == 401


def test_the_admin_key_opens_no_workspaces_route(world):
    for path in ("/api/usage", "/api/leads", "/api/openapi.json", "/api/settings"):
        assert world.client.get(path, headers=ADMIN).status_code == 401
    with world.factory() as session:
        assert session.scalars(select(ApiCall)).all() == []


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_without_an_admin_key_there_is_no_admin_api(tmp_path, method, path):
    world = make_world(tmp_path)
    try:
        for headers in (ADMIN, bearer(ENV_KEY), {}):
            response = world.client.request(method, path, headers=headers, json={})
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "not_found"
    finally:
        world.engine.dispose()


def test_the_admin_key_is_long_and_not_the_workspaces_key():
    def settings(**values):
        return Settings(dashboard_password="x", session_secret="x", _env_file=None, **values)

    assert settings(wingman_admin_key="").wingman_admin_key is None
    with pytest.raises(ValidationError, match="WINGMAN_ADMIN_KEY"):
        settings(wingman_admin_key="short")
    with pytest.raises(ValidationError, match="must differ from WINGMAN_API_KEY"):
        settings(wingman_admin_key=ENV_KEY, wingman_api_key=ENV_KEY)


# ---------------------------------------------------------------- making one


def test_a_new_workspace_and_its_key_work_at_once(world):
    made = make(world, wingman_effort="low")

    assert (made["slug"], made["name"], made["status"]) == ("acme", "Acme Events", "active")
    assert made["settings"] == {"wingman_effort": "low"}
    assert made["key"]["name"] == "operator" and made["last_activity_at"] is None
    secret = made["key"]["secret"]
    assert world.client.get("/api/usage", headers=bearer(secret)).status_code == 200
    # Nothing of the default workspace's comes with it, .env's settings included.
    leads = world.client.get("/api/leads", headers=bearer(secret))
    assert leads.json()["error"]["code"] == "knowledge_not_ready"
    with world.factory() as session:
        workspace = session.scalars(select(Workspace).where(Workspace.slug == "acme")).one()
        key = session.get(ApiKey, made["key"]["id"])
        assert workspace.id != 1 and key.workspace_id == workspace.id


def test_the_keys_secret_is_shown_once(world):
    secret = make(world)["key"]["secret"]

    one, every = admin(world, "get", "/acme"), admin(world, "get")

    assert secret not in one.text and secret not in every.text
    [key] = one.json()["keys"]
    assert secret.startswith(key["hint"].rstrip("…")) and "secret" not in key
    assert [w["slug"] for w in every.json()["workspaces"]] == ["default", "acme"]


def test_a_slug_is_used_once(world):
    make(world)

    for slug in ("acme", "default"):
        again = admin(world, "post", json={"slug": slug, "name": "Another"})
        assert again.status_code == 409
        assert again.json()["error"]["code"] == "slug_taken"
    assert len(admin(world, "get").json()["workspaces"]) == 2


@pytest.mark.parametrize(
    "body",
    [
        {"slug": "Acme", "name": "x"},
        {"slug": "a--b", "name": "x"},
        {"slug": "acme\n", "name": "x"},
        {"slug": "a" * 65, "name": "x"},
        {"slug": "acme", "name": "  "},
        {"slug": "acme"},
        {"slug": "acme", "name": "x", "status": "suspended"},
        {"slug": "acme", "name": "x", "settings": {"relay_send_url": "https://a.example/send"}},
        {"slug": "acme", "name": "x", "settings": {"dashboard_password": "x"}},
    ],
)
def test_one_that_wont_do_writes_nothing(world, body):
    before = changes(world)

    refused = admin(world, "post", json=body)

    assert refused.status_code == 422, refused.text
    assert [w["slug"] for w in admin(world, "get").json()["workspaces"]] == ["default"]
    assert changes(world) == before
    with world.factory() as session:
        assert [k.source for k in session.scalars(select(ApiKey))] == ["env"]


# ---------------------------------------------------------------- its settings


def test_settings_are_changed_and_a_secret_shows_as_a_hint(world):
    make(world, wingman_effort="low")
    relay = {"relay_send_url": "https://acme.example/send", "relay_secret": RELAY_SECRET}

    saved = admin(world, "put", "/acme/settings", json={"settings": relay})

    assert saved.status_code == 200, saved.text
    stored = saved.json()["settings"]
    assert stored["relay_send_url"] == relay["relay_send_url"]
    assert stored["wingman_effort"] == "low"
    assert stored["relay_secret"].endswith("tail") and RELAY_SECRET not in saved.text
    cleared = admin(world, "put", "/acme/settings", json={"settings": dict.fromkeys(relay)})
    assert cleared.json()["settings"] == {"wingman_effort": "low"}


def test_settings_that_dont_pass_are_422_and_change_nothing(world):
    make(world, wingman_effort="low")

    refused = admin(
        world,
        "put",
        "/acme/settings",
        json={"settings": {"wingman_effort": "high", "relay_secret": RELAY_SECRET}},
    )

    assert refused.status_code == 422
    error = refused.json()["error"]
    assert error["code"] == "invalid_settings" and error["problems"]
    assert RELAY_SECRET not in refused.text
    assert admin(world, "get", "/acme").json()["settings"] == {"wingman_effort": "low"}


# ---------------------------------------------------------------- its keys


def test_another_key_is_made_and_revoked(world):
    first = make(world)["key"]

    made = admin(world, "post", "/acme/keys", json={"name": "Reports"})

    assert made.status_code == 201
    key = made.json()
    assert world.client.get("/api/usage", headers=bearer(key["secret"])).status_code == 200
    assert admin(world, "post", "/acme/keys", json={"name": " "}).status_code == 422
    for _ in range(2):  # again changes nothing
        revoked = admin(world, "delete", f"/acme/keys/{key['id']}")
        assert revoked.status_code == 200 and revoked.json()["revoked_at"] is not None
    assert world.client.get("/api/usage", headers=bearer(key["secret"])).status_code == 401
    assert world.client.get("/api/usage", headers=bearer(first["secret"])).status_code == 200
    assert [c[1:3] for c in changes(world)].count(("api_key", "Reports")) == 2


def test_a_key_is_revoked_only_through_its_own_workspace(world):
    make(world)
    other = make(world, "other")["key"]

    refused = admin(world, "delete", f"/acme/keys/{other['id']}")

    assert refused.status_code == 404
    assert refused.json()["error"]["code"] == "key_not_found"
    assert world.client.get("/api/usage", headers=bearer(other["secret"])).status_code == 200


# ---------------------------------------------------------------- suspending


def test_suspend_refuses_its_keys_and_resume_restores_them(world):
    key = bearer(make(world)["key"]["secret"])

    for _ in range(2):  # again changes nothing
        assert admin(world, "post", "/acme/suspend").json()["status"] == "suspended"
    refused = world.client.get("/api/usage", headers=key)
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "workspace_suspended"
    assert world.client.get("/api/usage", headers=bearer(ENV_KEY)).status_code == 200
    assert admin(world, "post", "/acme/resume").json()["status"] == "active"
    assert world.client.get("/api/usage", headers=key).status_code == 200

    status = [c[3:] for c in changes(world) if c[1] == "workspace_status"]
    assert status == [
        ({}, {"status": "active"}, "admin"),
        ({"status": "active"}, {"status": "suspended"}, "admin"),
        ({"status": "suspended"}, {"status": "active"}, "admin"),
    ]


def test_an_unknown_workspace_is_404(world):
    for method, path, body in (
        ("get", "/nobody", None),
        ("put", "/nobody/settings", {"settings": {}}),
        ("post", "/nobody/keys", {"name": "x"}),
        ("delete", "/nobody/keys/1", None),
        ("post", "/nobody/suspend", None),
        ("post", "/nobody/resume", None),
    ):
        response = admin(world, method, path, json=body)
        assert response.status_code == 404, path
        assert response.json()["error"]["code"] == "workspace_not_found"


# ---------------------------------------------------------------- what is kept of it


def test_changes_are_in_its_own_history_and_sent_to_nobody_else(world):
    assert world.integration.events() is not None  # the default workspace has an events address
    secret = make(world, wingman_effort="low")["key"]["secret"]
    admin(world, "post", "/acme/keys", json={"name": "Reports"})

    ours = world.client.get("/api/settings/history", headers=bearer(secret)).json()
    theirs = world.client.get("/api/settings/history", headers=bearer(ENV_KEY)).json()

    assert [(c["setting"], c["target"], c["by"]) for c in ours["changes"]] == [
        ("api_key", "Reports", "admin"),
        ("workspace", None, "admin"),
        ("api_key", "operator", "admin"),
        ("workspace_status", None, "admin"),
    ]
    assert theirs["changes"] == []
    assert secret not in json.dumps(ours)
    with world.factory() as session:
        assert session.scalars(select(Event)).all() == []


def test_last_activity_is_the_keys_last_call(world):
    secret = make(world)["key"]["secret"]
    world.client.get("/api/usage", headers=bearer(secret))

    seen = admin(world, "get", "/acme").json()

    assert seen["last_activity_at"].startswith(START.strftime("%Y-%m-%dT%H:%M"))
    listed = {w["slug"]: w["last_activity_at"] for w in admin(world, "get").json()["workspaces"]}
    assert listed == {"default": None, "acme": seen["last_activity_at"]}
