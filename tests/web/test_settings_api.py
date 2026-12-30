"""Settings on the messaging API (BW-90): the page's view and changes, each kept with who made
it and sent as `settings.changed`; automatic before it is ready only when forced."""

import pytest
from sqlalchemy import select
from test_settings_page import add_decided_drafts
from world import World

from wingman_leads.core import automation
from wingman_leads.db.models import CategorySetting, Event, SettingsChange, StageSetting

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=KEY, events=True)
    w.login()
    yield w
    w.engine.dispose()


def call(world, method, url, **kwargs):
    return world.client.request(method, url, headers=AUTH, **kwargs)


def ok(r):
    assert r.status_code == 200, r.text
    return r.json()


def changes(world) -> list[SettingsChange]:
    with world.factory() as session:
        return list(session.scalars(select(SettingsChange).order_by(SettingsChange.id)))


def events(world) -> list[dict]:
    with world.factory() as session:
        rows = session.scalars(select(Event).where(Event.type == "settings.changed"))
        return [r.payload for r in rows]


def mode(world, model, key) -> str | None:
    with world.factory() as session:
        row = session.get(model, (1, key))
        return row.mode if row else None


def ready(world, category="price"):
    add_decided_drafts(world.factory, category, sent=automation.MIN_DECIDED)


# ---------------------------------------------------------------- reading


def test_the_view_matches_the_page(world):
    ready(world)
    got = ok(call(world, "GET", "/api/settings"))

    page = world.client.get("/settings").text
    for c in got["categories"]:
        assert f'id="category-{c["id"]}"' in page
    price = next(c for c in got["categories"] if c["id"] == "price")
    assert price["readiness"]["ready"] and price["readiness"]["decided"] == automation.MIN_DECIDED
    assert price["mode"] == "approval"
    assert "Ready for automatic" in page
    assert [s["id"] for s in got["stages"]] == ["welcome", "payment", "ticket"]
    assert [s["template"] for s in got["stages"]][:2] == ["event_welcome", "event_payment_link"]
    assert got["drafting"]["model"] in {m["id"] for m in got["drafting"]["models"]}
    assert got["reply_wait"]["from_settings_page"] is False
    assert got["whatsapp"] == {
        "connected": False,
        "phone_number_id": None,
        "business_account_id": None,
        "webhook_url": None,
        "last_inbound_at": None,
        "last_report_at": None,
    }
    assert got["ready_when"]["min_decided"] == automation.MIN_DECIDED


# ---------------------------------------------------------------- modes


def test_a_ready_category_switches_as_on_the_page(world):
    ready(world)

    got = ok(call(world, "PUT", "/api/settings/categories/price/mode", json={"mode": "auto"}))

    assert got["mode"] == "auto"
    assert mode(world, CategorySetting, "price") == "auto"
    [change] = changes(world)
    assert (change.setting, change.target, change.before, change.after) == (
        "category_mode",
        "price",
        {"mode": "approval"},
        {"mode": "auto"},
    )
    assert (change.by, change.api_key_id, change.forced) == ("from .env", 1, False)
    [event] = events(world)
    assert event["lead"] is None
    assert event["data"]["setting"] == "category_mode" and event["data"]["by"] == "from .env"


def test_the_page_keeps_its_changes_too(world):
    ready(world)

    r = world.client.post("/settings/categories/price/mode", data={"mode": "auto"})

    assert r.status_code == 303
    [change] = changes(world)
    assert (change.by, change.api_key_id, change.forced) == ("dashboard", None, False)
    assert len(events(world)) == 1
    history = ok(call(world, "GET", "/api/settings/history"))["changes"]
    assert [(c["setting"], c["by"]) for c in history] == [("category_mode", "dashboard")]


def test_an_unready_category_is_refused_without_force(world):
    r = call(world, "PUT", "/api/settings/categories/price/mode", json={"mode": "auto"})

    assert r.status_code == 409
    assert r.json()["error"]["code"] == "not_ready"
    assert r.json()["error"]["readiness"]["ready"] is False
    assert mode(world, CategorySetting, "price") is None
    assert changes(world) == [] and events(world) == []

    got = ok(
        call(
            world,
            "PUT",
            "/api/settings/categories/price/mode",
            json={"mode": "auto", "force": True},
        )
    )
    assert got["mode"] == "auto"
    [change] = changes(world)
    assert change.forced
    assert events(world)[0]["data"]["forced"] is True


def test_switching_back_needs_no_readiness(world):
    call(world, "PUT", "/api/settings/categories/price/mode", json={"mode": "auto", "force": True})
    got = ok(call(world, "PUT", "/api/settings/categories/price/mode", json={"mode": "approval"}))
    assert got["mode"] == "approval"
    assert [c.forced for c in changes(world)] == [True, False]


def test_no_change_is_not_kept(world):
    ok(call(world, "PUT", "/api/settings/categories/price/mode", json={"mode": "approval"}))
    assert changes(world) == [] and events(world) == []


def test_a_sensitive_or_unknown_category(world):
    sensitive = next(c for c in world.holder.current.categories if c.sensitive).id
    r = call(world, "PUT", f"/api/settings/categories/{sensitive}/mode", json={"mode": "auto"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "sensitive"

    r = call(world, "PUT", "/api/settings/categories/nope/mode", json={"mode": "auto"})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "category_not_found"
    r = call(world, "PUT", "/api/settings/categories/price/mode", json={"mode": "sometimes"})
    assert r.status_code == 422


def test_a_stage_mode_and_an_unknown_stage(world):
    r = call(world, "PUT", "/api/settings/stages/welcome/mode", json={"mode": "auto"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "not_ready"

    got = ok(
        call(
            world, "PUT", "/api/settings/stages/welcome/mode", json={"mode": "auto", "force": True}
        )
    )

    assert got["mode"] == "auto"
    assert mode(world, StageSetting, "welcome") == "auto"
    [change] = changes(world)
    assert (change.setting, change.target, change.forced) == ("stage_mode", "welcome", True)
    for stage in ("call", "nope"):
        r = call(world, "PUT", f"/api/settings/stages/{stage}/mode", json={"mode": "approval"})
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "stage_not_found"


# ---------------------------------------------------------------- drafting and the wait


def test_drafting_changes_as_on_the_page(world):
    got = ok(
        call(
            world,
            "PUT",
            "/api/settings/drafting",
            json={"model": "claude-sonnet-5-5", "effort": "high"},
        )
    )

    assert (got["model"], got["effort"]) == ("claude-sonnet-5-5", "high")
    page = world.client.get("/settings").text
    assert 'value="claude-sonnet-5-5" selected' in page
    [change] = changes(world)
    assert change.after == {"model": "claude-sonnet-5-5", "effort": "high"}
    assert len(events(world)) == 1


@pytest.mark.parametrize(
    "body", [{"model": "gpt-9", "effort": "low"}, {"model": "claude-opus-5-5", "effort": "max"}]
)
def test_an_invalid_model_or_effort_is_422(world, body):
    before = ok(call(world, "GET", "/api/settings"))["drafting"]

    r = call(world, "PUT", "/api/settings/drafting", json=body)

    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_choice"
    assert ok(call(world, "GET", "/api/settings"))["drafting"] == before
    assert changes(world) == [] and events(world) == []


def test_the_reply_wait_is_set_and_cleared(world):
    yaml_seconds = world.holder.current.settings.debounce_seconds

    got = ok(call(world, "PUT", "/api/settings/reply-wait", json={"seconds": 45}))
    assert (got["seconds"], got["from_settings_page"]) == (45, True)
    got = ok(call(world, "PUT", "/api/settings/reply-wait", json={"seconds": None}))
    assert (got["seconds"], got["from_settings_page"]) == (yaml_seconds, False)

    assert [c.after for c in changes(world)] == [
        {"seconds": 45, "from_settings_page": True},
        {"seconds": yaml_seconds, "from_settings_page": False},
    ]
    assert len(events(world)) == 2
    assert call(world, "PUT", "/api/settings/reply-wait", json={"seconds": 9999}).status_code == 422


def test_the_routes_need_a_key(world):
    assert world.client.get("/api/settings").status_code == 401
    r = world.client.put("/api/settings/drafting", json={"model": "x", "effort": "low"})
    assert r.status_code == 401


@pytest.mark.parametrize("path", ["categories/price", "stages/welcome"])
def test_asking_for_automatic_again_is_not_refused(world, path):
    """Readiness is only for the switch: a retry after a lost answer must succeed unchanged."""
    ready(world)
    url = f"/api/settings/{path}/mode"
    ok(call(world, "PUT", url, json={"mode": "auto", "force": True}))

    got = ok(call(world, "PUT", url, json={"mode": "auto"}))

    assert got["mode"] == "auto"
    assert len(changes(world)) == 1 and len(events(world)) == 1
