"""An API key opens its own workspace and nothing else (BW-121). The first test goes over every
route in the OpenAPI document, so a new one is covered as soon as it exists."""

import json
import shutil
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_workspaces import KEY as ENV_KEY
from test_workspaces import MARK, add_other_workspace
from test_workspaces import OTHER_KEY as FIRST_KEY
from world import EVENTCO, START, World

from wingman_leads.core import api_keys
from wingman_leads.db.base import Base
from wingman_leads.db.models import ApiCall, ClaudeCall, Draft, Event, Lead, Workspace
from wingman_leads.web.api import ADMIN_PREFIX, _openapi

SECOND = 2
UNKNOWN = 987654
DOCUMENT = _openapi()
ROUTES = [
    (method, path)
    for path, operations in DOCUMENT["paths"].items()
    if not path.startswith(ADMIN_PREFIX)
    for method in operations
]
# What a `{name}` in a path is the id of (`add_other_workspace`), by where the path starts.
IDS = {
    "/api/messages/{ref}": "reply",
    "/api/drafts/{draft_id}": "draft",
    "/api/leads/{ref}": "lead",
    "/templates/proposals/{proposal_id}": "template_send",
    "/api/knowledge/versions/{version_id}": "version",
    "/api/setup/proposals/{proposal_id}": "proposal",
    "/api/setup/template-drafts/{draft_id}": "template_draft",
    "/api/events/{event_id}": "event",
}
# Names of things that are no row of a workspace.
NAMES = {"{name}": "faqs.yaml", "{run_id}": "1", "{item}": "1"}
NAMES |= {"{category_id}": "price", "{stage_id}": "welcome"}
# Bodies for routes whose documented example has its secrets left out.
BODIES = {
    ("put", "/api/integration"): {
        "relay": {"send_url": "https://second.example/send", "secret": "r" * 40},
        "events": {"url": "https://second.example/events", "secret": "e" * 40},
    }
}


def bearer(secret: str) -> dict:
    return {"Authorization": f"Bearer {secret}"}


@pytest.fixture(scope="module", params=["with knowledge", "without knowledge"])
def two(tmp_path_factory, request):
    """A world whose default workspace has one of everything, and a second, empty workspace, whose
    knowledge is ready or not. Returns the world, the first's ids and the second's key. Shared:
    nothing here may change the first."""
    folder = tmp_path_factory.mktemp("two")
    if request.param == "with knowledge":
        shutil.copytree(EVENTCO, folder / "workspaces" / "second")
    settings = dict(
        knowledge_root=folder / "workspaces", offerings_saved_copy=folder / "offerings.json"
    )
    world = World(folder, events=True, settings=settings)
    world.second_has_knowledge = request.param == "with knowledge"
    ids = add_other_workspace(world, workspace_id=1)
    with world.factory() as session:
        session.add(Workspace(id=1, slug="default", name="Default", status="active"))
        session.add(Workspace(id=SECOND, slug="second", name="Second", status="active"))
        session.commit()
        _, secret = api_keys.create(session, SECOND, "second's", world.clock())
    yield world, ids, secret
    world.engine.dispose()


def fill(path: str, ids: dict[str, int] | None) -> str:
    """The path with the first workspace's ids, or unknown ones."""
    for pattern, kind in IDS.items():
        if pattern in path:
            wanted = str(ids[kind] if ids is not None else UNKNOWN)
            path = path.replace(pattern, pattern[: pattern.index("{")] + wanted)
    for name, value in NAMES.items():
        path = path.replace(name, value)
    assert "{" not in path, f"say in IDS what {path} is about"
    return path


def call(world: World, method: str, path: str, ids, secret: str, **params):
    content = DOCUMENT["paths"][path][method].get("requestBody", {}).get("content", {})
    body = BODIES.get((method, path)) or content.get("application/json", {}).get("example")
    return world.client.request(
        method, fill(path, ids), headers=bearer(secret), json=body, params=params
    )


def rows(world: World) -> dict[str, list]:
    """Every row of the first workspace but its usage, and of the tables without one."""
    found = {}
    with world.engine.connect() as connection:
        for table in Base.metadata.sorted_tables:
            query = select(table)
            if "workspace_id" in table.c:
                query = query.where(table.c.workspace_id == 1)
            found[table.name] = [tuple(row) for row in connection.execute(query)]
    return found


@pytest.mark.parametrize(("method", "path"), ROUTES, ids=lambda v: v)
def test_a_second_workspaces_key_neither_reads_nor_changes_the_first(two, method, path):
    world, ids, secret = two
    before, live = rows(world), world.holder.current

    response = call(world, method, path, ids, secret)

    assert rows(world) == before and world.holder.current is live
    assert MARK not in response.text
    if "{" in path:
        # Nothing tells an id that is another workspace's from one that is nobody's.
        unknown = call(world, method, path, None, secret)
        assert (response.status_code, response.json()) == (unknown.status_code, unknown.json())
    error = response.json()["error"] if response.status_code == 409 else dict(code=None)
    if error["code"] == "not_ready":
        assert error["missing"] == ["claude"]
    elif error["code"] in ("not_connected", "message_id_conflict"):
        # Its channels are its own (BW-123): none is connected to check, and the documented
        # message in and message out have the same id.
        pass
    elif world.second_has_knowledge:
        # Its own knowledge answers, or refuses the example body.
        assert error["code"] != "knowledge_not_ready"
        assert response.status_code in (200, 201, 404, 409, 422), response.text
    elif error["code"] is not None:
        assert error["code"] == "knowledge_not_ready"
        assert any("file is missing" in problem for problem in error["problems"])
    else:
        assert response.status_code == (404 if "{" in path else 200), response.text


@pytest.mark.parametrize("by", ["wingman_id", "external_id"])
@pytest.mark.parametrize("way", [("get", "messages"), ("post", "handled-outside")])
def test_a_lead_is_not_found_by_either_id(two, by, way):
    world, ids, secret = two
    ref = ids["lead"] if by == "wingman_id" else "lead-1"
    method, action = way

    response = world.client.request(
        method,
        f"/api/leads/{ref}/{action}",
        params={"by": by},
        headers=bearer(secret),
        json={"decided_by": "Mira"},
    )

    assert response.status_code == 404


def test_the_first_workspaces_own_key_finds_all_of_it(two):
    """The ids and lists above are right: with the owner's key they answer."""
    world, ids, _ = two
    for path in (
        "/api/drafts?status=all",
        "/api/events?status=dead",
        "/api/settings/history",
        "/api/usage",
        f"/api/leads/{ids['lead']}/messages",
        f"/api/drafts/{ids['draft']}",
        f"/api/setup/proposals/{ids['proposal']}",
        f"/api/setup/template-drafts/{ids['template_draft']}",
    ):
        response = world.client.get(path, headers=bearer(FIRST_KEY))
        assert response.status_code == 200, (path, response.text)
        # A draft is told by its id here.
        assert MARK in response.text or f'"id":{ids["draft"]}' in response.text, path


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=ENV_KEY, events=True)
    with w.factory() as session:
        session.add(Workspace(id=1, slug="default", name="Default", status="active"))
        session.add(Workspace(id=SECOND, slug="second", name="Second", status="active"))
        session.commit()
    yield w
    w.engine.dispose()


def second_key(world: World) -> str:
    with world.factory() as session:
        return api_keys.create(session, SECOND, "second's", world.clock())[1]


def test_the_env_key_opens_the_default_workspace(world):
    world.inbound()

    response = world.client.get("/api/leads", headers=bearer(ENV_KEY))

    assert response.status_code == 200
    assert [lead["display_name"] for lead in response.json()["leads"]] == ["Asha"]
    with world.factory() as session:
        assert api_keys.find(session, ENV_KEY).workspace_id == 1


def test_a_second_workspaces_own_rows_are_its_to_read_and_change(world):
    secret = second_key(world)
    world.inbound()
    ids = add_other_workspace(world)

    drafts = world.client.get("/api/drafts", headers=bearer(secret)).json()["drafts"]
    messages = world.client.get(f"/api/leads/{ids['lead']}/messages", headers=bearer(secret))
    handled = world.client.post(
        f"/api/drafts/{ids['draft']}/handled-outside",
        headers=bearer(secret),
        json={"decided_by": "Mira"},
    )

    assert [d["id"] for d in drafts] == [ids["draft"]]
    assert messages.json()["total"] == 2
    assert handled.status_code == 200, handled.text
    with world.factory() as session:
        draft, lead = session.get(Draft, ids["draft"]), session.get(Lead, ids["lead"])
        assert (draft.status, draft.decided_by) == ("handled_outside", "Mira")
        assert lead.handled_at is not None and lead.draft_due_at is None
        # It has an events address of its own (BW-123): the event is its, not the default's.
        closed = [e for e in session.scalars(select(Event)) if e.type == "draft.decided"]
        assert [e.workspace_id for e in closed] == [SECOND]


def test_a_suspended_workspaces_key_is_refused_until_it_is_resumed(world):
    secret = second_key(world)
    usage = "/api/usage"

    def set_status(status):
        with world.factory() as session:
            session.get(Workspace, SECOND).status = status
            session.commit()

    assert world.client.get(usage, headers=bearer(secret)).status_code == 200
    set_status("suspended")
    refused = world.client.get(usage, headers=bearer(secret))
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "workspace_suspended"
    assert world.client.get("/api/openapi.json", headers=bearer(secret)).status_code == 403
    # The other workspaces' keys are as they were.
    assert world.client.get(usage, headers=bearer(ENV_KEY)).status_code == 200
    set_status("active")
    assert world.client.get(usage, headers=bearer(secret)).status_code == 200


def test_usage_and_spend_are_the_callers_workspaces(world):
    secret = second_key(world)
    now = world.clock()
    with world.factory() as session:
        ours = api_keys.find(session, secret)
        theirs = api_keys.find(session, ENV_KEY)
        for caller, cost in ((ours, 0.25), (theirs, 4.0)):
            session.add(
                ClaudeCall(
                    workspace_id=caller.workspace_id,
                    api_key_id=caller.id,
                    kind="draft",
                    model="claude-haiku-5-5",
                    cost_usd=cost,
                    at=now,
                    day=now.date(),
                )
            )
        session.commit()
    world.client.get("/api/drafts", headers=bearer(secret))
    for _ in range(3):
        world.client.get("/api/drafts", headers=bearer(ENV_KEY))

    seen = world.client.get("/api/usage", headers=bearer(secret)).json()
    asked = world.client.get(f"/api/usage?key={theirs.id}", headers=bearer(secret)).json()

    assert (seen["calls"], seen["claude_calls"], seen["cost_usd"]) == (1, 1, 0.25)
    assert {u["key"]["name"] for u in seen["usage"]} == {"second's"}
    assert (asked["usage"], asked["calls"], asked["cost_usd"]) == ([], 0, 0)
    with world.factory() as session:
        recorded = session.execute(select(ApiCall.workspace_id, ApiCall.api_key_id)).all()
    assert set(recorded) == {(1, theirs.id), (SECOND, ours.id)}


def test_a_key_is_only_its_own_workspaces_to_list_and_revoke(world):
    secret = second_key(world)
    with world.factory() as session:
        ours = api_keys.find(session, secret).id
        assert [k.id for k in api_keys.all_keys(session, SECOND)] == [ours]
        assert ours not in [k.id for k in api_keys.all_keys(session, 1)]
        assert api_keys.revoke(session, 1, ours, START) is None
        assert api_keys.revoke(session, SECOND, ours, START).revoked_at == START
        assert api_keys.find(session, secret) is None


def test_old_usage_of_every_workspace_is_deleted(world):
    secret = second_key(world)
    with world.factory() as session:
        for caller in (api_keys.find(session, secret), api_keys.find(session, ENV_KEY)):
            for days_ago in (1, 91):
                api_keys.record_call(
                    world.engine,
                    caller.id,
                    workspace_id=caller.workspace_id,
                    method="GET",
                    route="/api/leads",
                    status=200,
                    duration_ms=1,
                    at=START - timedelta(days=days_ago),
                )
        assert api_keys.prune(session, START) == 2
        left = session.execute(select(ApiCall.workspace_id, ApiCall.at)).all()
    assert sorted(left) == [(1, START - timedelta(days=1)), (SECOND, START - timedelta(days=1))]


def test_the_document_says_what_each_route_needs():
    operations = {(m, p): DOCUMENT["paths"][p][m]["responses"] for m, p in ROUTES}

    assert all("workspace_suspended" in r["403"]["description"] for r in operations.values())
    # A message is taken in with or without the workspace's knowledge, as from WhatsApp.
    assert "not_ready" not in json.dumps(operations["post", "/api/messages/inbound"])
    leads = json.dumps(operations["get", "/api/leads"]["409"])
    assert "`knowledge_not_ready`" in leads and "`not_ready`" not in leads
    assert "not_ready" not in json.dumps(operations["get", "/api/usage"])
