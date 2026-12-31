"""API keys made on the Settings page, the `.env` key kept as one of them, and the usage log of
every call made with a key (BW-84)."""

import hashlib
import re
import threading
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from world import START, World

from wingman_leads.core import api_keys
from wingman_leads.core.worker import WorkerThread
from wingman_leads.db.models import ApiCall, ApiKey

ENV_KEY = "wk_test_0123456789abcdef0123456789abcdef"
LEADS = "/api/leads"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


def bearer(secret: str) -> dict:
    return {"Authorization": f"Bearer {secret}"}


def make_key(world: World, name: str = "Your CRM") -> str:
    page = world.client.post("/settings/api-keys", data={"name": name})
    assert page.status_code == 200
    match = re.search(r'<code class="api-secret">([^<]+)</code>', page.text)
    assert match, "the new secret is shown on the page"
    return match.group(1)


def keys(world: World) -> list[ApiKey]:
    with world.factory() as session:
        return list(session.scalars(select(ApiKey).order_by(ApiKey.id)))


def calls(world: World) -> list[ApiCall]:
    with world.factory() as session:
        return list(session.scalars(select(ApiCall).order_by(ApiCall.id)))


# ---------------------------------------------------------------- keys


def test_a_new_key_works_at_once_and_starts_with_the_prefix(world):
    secret = make_key(world)

    assert secret.startswith("wm_live_")
    assert len(secret) > 40
    assert world.client.get(LEADS, headers=bearer(secret)).status_code == 200


def test_only_the_hash_of_the_secret_is_stored(world):
    secret = make_key(world)

    [key] = keys(world)
    assert key.secret_hash == hashlib.sha256(secret.encode()).hexdigest()
    assert key.name == "Your CRM"
    assert key.source == "dashboard"
    assert key.created_at == START
    assert secret not in key.hint and key.hint.startswith("wm_live_")
    with world.engine.connect() as connection:
        dump = "\n".join(connection.connection.iterdump())
    assert secret not in dump


def test_the_secret_is_shown_once(world):
    secret = make_key(world)

    page = world.client.get("/settings")
    assert "Your CRM" in page.text
    assert secret not in page.text


def test_a_revoked_key_gets_401_at_once(world):
    secret = make_key(world)
    [key] = keys(world)
    assert world.client.get(LEADS, headers=bearer(secret)).status_code == 200

    revoked = world.client.post(f"/settings/api-keys/{key.id}/revoke")

    assert revoked.status_code == 303
    refused = world.client.get(LEADS, headers=bearer(secret))
    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "unauthorized"
    assert keys(world)[0].revoked_at == START


def test_revoking_one_key_leaves_the_others(world):
    first, second = make_key(world, "one"), make_key(world, "two")
    world.client.post(f"/settings/api-keys/{keys(world)[0].id}/revoke")

    assert world.client.get(LEADS, headers=bearer(first)).status_code == 401
    assert world.client.get(LEADS, headers=bearer(second)).status_code == 200


def test_revoking_an_unknown_key_is_404(world):
    assert world.client.post("/settings/api-keys/999/revoke").status_code == 404


@pytest.mark.parametrize("name", ["", "   ", "x" * 61])
def test_a_key_needs_a_sensible_name(world, name):
    page = world.client.post("/settings/api-keys", data={"name": name})

    assert page.status_code == 400
    assert keys(world) == []


def test_the_keys_section_needs_a_login(tmp_path):
    world = World(tmp_path)
    try:
        assert world.client.post("/settings/api-keys", data={"name": "x"}).status_code == 303
        assert keys(world) == []
    finally:
        world.engine.dispose()


def test_the_settings_page_lists_keys_with_their_last_use(world):
    secret = make_key(world)
    world.clock.at = START + timedelta(hours=2)
    world.client.get(LEADS, headers=bearer(secret))

    page = world.client.get("/settings").text

    assert 'id="api-keys"' in page
    assert "Your CRM" in page
    assert "16 Dec 12:00 UTC" in page


# ---------------------------------------------------------------- the .env key


def test_the_env_key_still_works_as_the_key_from_env(tmp_path):
    world = World(tmp_path, api_key=ENV_KEY)
    try:
        assert world.client.get(LEADS, headers=bearer(ENV_KEY)).status_code == 200
        [key] = keys(world)
        assert key.name == "from .env"
        assert key.source == "env"
        assert key.secret_hash == hashlib.sha256(ENV_KEY.encode()).hexdigest()
        assert ENV_KEY not in key.hint
        assert calls(world)[0].api_key_id == key.id
    finally:
        world.engine.dispose()


def test_a_changed_or_removed_env_key_revokes_the_old_one(tmp_path):
    from wingman_leads.db.base import Base, make_engine, make_session_factory

    engine = make_engine(f"sqlite:///{tmp_path / 'keys.db'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        api_keys.sync_env_key(session, ENV_KEY, START)
        api_keys.sync_env_key(session, ENV_KEY, START)  # a restart with the same key
        assert api_keys.find(session, ENV_KEY) is not None
        api_keys.sync_env_key(session, "n" * 40, START)
        assert api_keys.find(session, ENV_KEY) is None
        assert api_keys.find(session, "n" * 40) is not None
        api_keys.sync_env_key(session, None, START)
        assert api_keys.find(session, "n" * 40) is None
        assert session.scalar(select(func.count()).select_from(ApiKey)) == 2
    engine.dispose()


def test_an_env_key_the_owner_revoked_stays_revoked_after_a_restart(tmp_path):
    from wingman_leads.db.base import Base, make_engine, make_session_factory

    engine = make_engine(f"sqlite:///{tmp_path / 'keys.db'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        api_keys.sync_env_key(session, ENV_KEY, START)
        key = session.scalars(select(ApiKey)).one()
        api_keys.revoke(session, 1, key.id, START)
        api_keys.sync_env_key(session, ENV_KEY, START + timedelta(days=1))
        assert api_keys.find(session, ENV_KEY) is None
    engine.dispose()


# ---------------------------------------------------------------- the usage log


def _routes() -> list[tuple[str, str]]:
    """Every API route a workspace's key opens, as (method, pattern): the OpenAPI document's, and
    the document itself."""
    from wingman_leads.web.api import ADMIN_PREFIX, PREFIX, _openapi

    found = [("GET", f"{PREFIX}/openapi.json")]
    for path, operations in _openapi()["paths"].items():
        if not path.startswith(ADMIN_PREFIX):
            found.extend((method.upper(), path) for method in operations)
    return found


def test_every_api_route_writes_one_usage_row_with_its_pattern(world):
    secret = make_key(world)
    [key] = keys(world)
    routes = _routes()
    assert len(routes) >= 15

    for n, (method, pattern) in enumerate(routes):
        # Path ids a lead's phone number could sit in: never stored.
        raw = re.sub(r"\{[^}]+\}", "919812345678", pattern)
        response = world.client.request(method, raw, headers=bearer(secret), json={})
        assert response.status_code < 500, (method, pattern, response.text)
        rows = calls(world)
        assert len(rows) == n + 1, (method, pattern)
        row = rows[-1]
        assert (row.api_key_id, row.method, row.route) == (key.id, method, pattern)
        assert row.status == response.status_code
        assert "919812345678" not in row.route
        assert row.duration_ms >= 0
        assert row.at == START and row.day == START.date()
    # Failures are recorded too: most of these bodies are refused.
    assert any(r.status >= 400 for r in calls(world))


def test_an_unknown_path_is_recorded_without_its_raw_path(world):
    secret = make_key(world)

    response = world.client.get("/api/leads/919812345678/nothing", headers=bearer(secret))

    assert response.status_code == 404
    [row] = calls(world)
    assert row.route == api_keys.NO_ROUTE
    assert row.status == 404


def test_a_call_that_breaks_is_recorded_as_500(world, monkeypatch):
    secret = make_key(world)

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("wingman_leads.web.leads_api.all_chats", broken)
    client = TestClient(world.client.app, raise_server_exceptions=False)
    response = client.get(LEADS, headers=bearer(secret))

    assert response.status_code == 500
    [row] = calls(world)
    assert (row.route, row.status) == (LEADS, 500)


def test_a_refused_key_writes_no_usage(world):
    world.client.get(LEADS, headers=bearer("wm_live_not-a-key"))
    assert calls(world) == []


def test_calls_are_recorded_against_the_key_that_made_them(world):
    one, two = make_key(world, "one"), make_key(world, "two")
    first, second = keys(world)

    world.client.get(LEADS, headers=bearer(one))
    world.client.get(LEADS, headers=bearer(two))
    world.client.get(LEADS, headers=bearer(two))

    assert [c.api_key_id for c in calls(world)] == [first.id, second.id, second.id]


def test_two_calls_at_once_both_record_and_the_later_last_use_wins(world):
    make_key(world)
    [key] = keys(world)
    engine = world.engine
    later = START + timedelta(minutes=5)
    barrier = threading.Barrier(2)
    errors = []

    def call(at):
        try:
            barrier.wait()
            api_keys.record_call(
                engine, key.id, method="GET", route=LEADS, status=200, duration_ms=1, at=at
            )
        except Exception as error:  # surfaced below
            errors.append(error)

    # The later call first, so a read-then-write would let the earlier one overwrite it.
    threads = [threading.Thread(target=call, args=(at,)) for at in (later, START)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(calls(world)) == 2
    assert keys(world)[0].last_used_at == later


def test_two_requests_at_once_with_one_key_both_record(world):
    secret = make_key(world)
    barrier = threading.Barrier(2)
    statuses = []

    def call():
        barrier.wait()
        statuses.append(world.client.get(LEADS, headers=bearer(secret)).status_code)

    threads = [threading.Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert statuses == [200, 200]
    assert len(calls(world)) == 2
    assert keys(world)[0].last_used_at == START


# ---------------------------------------------------------------- the usage summary


def _seed(world: World) -> tuple[ApiKey, ApiKey]:
    make_key(world, "one")
    make_key(world, "two")
    first, second = keys(world)
    for days_ago, key, status in [
        (0, first, 200),
        (0, first, 422),
        (0, second, 200),
        (1, first, 500),
        (40, first, 200),
    ]:
        api_keys.record_call(
            world.engine,
            key.id,
            method="GET",
            route=LEADS,
            status=status,
            duration_ms=3,
            at=START - timedelta(days=days_ago),
        )
    return first, second


def test_usage_sums_calls_and_errors_per_key_per_day(world):
    first, second = _seed(world)
    secret = make_key(world, "reader")

    response = world.client.get("/api/usage", headers=bearer(secret))

    assert response.status_code == 200
    body = response.json()
    assert body["from"] == "2026-11-17" and body["to"] == "2026-12-16"
    # The reader's own call is recorded after its answer, so it isn't in it.
    picked = [{k: u[k] for k in ("date", "key", "calls", "errors")} for u in body["usage"]]
    assert picked == [
        {"date": "2026-12-16", "key": {"id": first.id, "name": "one"}, "calls": 2, "errors": 1},
        {"date": "2026-12-16", "key": {"id": second.id, "name": "two"}, "calls": 1, "errors": 0},
        {"date": "2026-12-15", "key": {"id": first.id, "name": "one"}, "calls": 1, "errors": 1},
    ]
    assert (body["calls"], body["errors"]) == (4, 2)


def test_usage_matches_the_log(world):
    _seed(world)
    secret = make_key(world, "reader")
    for _ in range(3):
        world.client.get(LEADS, headers=bearer(secret))

    body = world.client.get(
        "/api/usage?from=2026-11-01&to=2026-12-16", headers=bearer(secret)
    ).json()

    rows = calls(world)[:-1]  # the usage call itself is recorded after it answered
    assert body["calls"] == len(rows)
    assert body["errors"] == sum(1 for r in rows if r.status >= 400)
    for item in body["usage"]:
        day_rows = [
            r
            for r in rows
            if r.day.isoformat() == item["date"] and r.api_key_id == item["key"]["id"]
        ]
        assert item["calls"] == len(day_rows)


def test_usage_filters_by_span_and_key(world):
    first, _ = _seed(world)
    secret = make_key(world, "reader")

    body = world.client.get(
        f"/api/usage?from=2026-11-01&to=2026-12-15&key={first.id}", headers=bearer(secret)
    ).json()

    assert [(u["date"], u["calls"]) for u in body["usage"]] == [
        ("2026-12-15", 1),
        ("2026-11-06", 1),
    ]


@pytest.mark.parametrize(
    "query", ["from=2026-12-16&to=2026-12-01", "from=2024-01-01&to=2026-12-16", "from=soon"]
)
def test_an_invalid_span_is_422(world, query):
    secret = make_key(world)
    response = world.client.get(f"/api/usage?{query}", headers=bearer(secret))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


def test_the_settings_page_shows_usage_per_key_per_day(world):
    _seed(world)

    page = world.client.get("/settings").text

    table = page[page.index('id="api-usage"') :]
    assert "16 Dec" in table and "15 Dec" in table
    # 40 days ago is outside the last 30 days.
    assert "06 Nov" not in table


# ---------------------------------------------------------------- retention


def test_usage_older_than_90_days_is_deleted(world):
    make_key(world)
    [key] = keys(world)
    for days_ago in (0, 89, 91):
        api_keys.record_call(
            world.engine,
            key.id,
            method="GET",
            route=LEADS,
            status=200,
            duration_ms=1,
            at=START - timedelta(days=days_ago),
        )

    WorkerThread(world.client.app.state.deps, interval=1).run_once(now=START)

    assert sorted((START - c.at).days for c in calls(world)) == [0, 89]
