"""The knowledge on the messaging API (BW-88): files read and saved with the editor's checks,
versions listed, read and restored, reload, the template refresh, and `knowledge.changed`."""

import json
import shutil
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from test_templates_page import FakeSource, hello
from world import EVENTCO, World

from wingman_leads.db.models import Event, KnowledgeVersion
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import FILES
from wingman_leads.knowledge.offerings_api import OfferingsApi

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
URL = "https://shop.example.com/api/offerings"
FAQ = """- id: parking
  question: Is there parking?
  answer: Yes, free parking behind the venue.
"""


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, copy)
    return copy


def make_world(tmp_path, folder, source=None) -> World:
    w = World(
        tmp_path,
        holder=KnowledgeHolder(folder),
        api_key=KEY,
        events=True,
        templates_source=source,
    )
    w.login()
    return w


@pytest.fixture
def world(tmp_path, folder):
    w = make_world(tmp_path, folder)
    yield w
    w.engine.dispose()


def get(world, url):
    r = world.client.get(url, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def put(world, name, text, revision):
    return world.client.put(
        f"/api/knowledge/files/{name}", json={"text": text, "revision": revision}, headers=AUTH
    )


def revision(world, name) -> str:
    return get(world, f"/api/knowledge/files/{name}")["revision"]


def versions(world) -> list[KnowledgeVersion]:
    with world.factory() as session:
        return list(session.scalars(select(KnowledgeVersion).order_by(KnowledgeVersion.id)))


def changed_events(world) -> list[dict]:
    with world.factory() as session:
        rows = session.scalars(
            select(Event).where(Event.type == "knowledge.changed").order_by(Event.id)
        )
        return [r.payload for r in rows]


# ---------------------------------------------------------------- reading


def test_the_live_version_and_each_files_revision(world, folder):
    got = get(world, "/api/knowledge")

    assert got["version"] == world.holder.current.version
    assert [f["name"] for f in got["files"]] == list(FILES)
    faqs = next(f for f in got["files"] if f["name"] == "faqs.yaml")
    assert faqs["exists"] and not faqs["from_api"]


def test_one_file_as_text(world, folder):
    got = get(world, "/api/knowledge/files/faqs.yaml")

    assert got["text"] == (folder / "faqs.yaml").read_text()
    assert world.client.get("/api/knowledge/files/secrets.env", headers=AUTH).status_code == 404


def test_the_entries_drafts_cite(world):
    got = get(world, "/api/knowledge/entries")

    k = world.holder.current
    assert [o["id"] for o in got["offerings"]] == [f"offering:{o.id}" for o in k.offerings]
    assert [f["id"] for f in got["faqs"]] == [f"faq:{f.id}" for f in k.faqs]
    assert got["business"] and got["policies"]
    page = world.client.get("/knowledge").text
    for entry in got["faqs"]:
        assert entry["id"] in page


# ---------------------------------------------------------------- saving


def test_a_save_makes_the_same_version_as_an_editor_save(tmp_path, folder):
    by_editor = make_world(tmp_path / "editor", folder)
    other = tmp_path / "other-knowledge"
    shutil.copytree(EVENTCO, other)
    by_api = make_world(tmp_path / "api", other)
    try:
        opened = revision(by_editor, "faqs.yaml")
        r = by_editor.client.post(
            "/knowledge/edit", data={"file": "faqs.yaml", "content": FAQ, "opened": opened}
        )
        assert r.status_code == 303

        r = put(by_api, "faqs.yaml", FAQ, revision(by_api, "faqs.yaml"))

        assert r.status_code == 200, r.text
        assert r.json()["version"] == by_api.holder.current.version
        assert by_api.holder.current.version == by_editor.holder.current.version
        assert (other / "faqs.yaml").read_text() == FAQ
        made = [(v.version, v.how, v.changed, v.files) for v in versions(by_api)]
        assert made == [(v.version, v.how, v.changed, v.files) for v in versions(by_editor)]
        assert made[-1][1:3] == ("save", ["faqs.yaml"])
    finally:
        by_editor.engine.dispose()
        by_api.engine.dispose()


def test_a_failing_save_writes_nothing(world, folder):
    before = (folder / "faqs.yaml").read_bytes()
    version = world.holder.current.version

    r = put(
        world, "faqs.yaml", "- id: parking\n  question: no answer\n", revision(world, "faqs.yaml")
    )

    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_knowledge"
    assert r.json()["error"]["problems"]
    assert (folder / "faqs.yaml").read_bytes() == before
    assert world.holder.current.version == version
    assert [v.how for v in versions(world)] == ["start"]
    assert changed_events(world) == []


def test_a_stale_revision_gets_409(world, folder):
    seen = revision(world, "faqs.yaml")
    assert put(world, "faqs.yaml", FAQ, seen).status_code == 200

    r = put(world, "faqs.yaml", FAQ.replace("free", "paid"), seen)

    assert r.status_code == 409
    assert r.json()["error"]["code"] == "changed_since"
    assert (folder / "faqs.yaml").read_text() == FAQ


def api_world(tmp_path, folder, bodies: list[bytes]) -> World:
    """Offerings from `offerings_url`: each fetch answers the next body (the last one repeats)."""
    (folder / "offerings.yaml").unlink()
    with (folder / "settings.yaml").open("a") as f:
        f.write(f"offerings_url: {URL}\n")

    def answer(request):
        return httpx.Response(200, content=bodies.pop(0) if len(bodies) > 1 else bodies[0])

    client = httpx.Client(transport=httpx.MockTransport(answer))
    api = OfferingsApi(client=client, saved_copy=tmp_path / "data" / "offerings.json")
    w = World(tmp_path, holder=KnowledgeHolder(folder, api), api_key=KEY, events=True)
    w.login()
    return w


def offerings_json() -> bytes:
    return (EVENTCO.parent / "api" / "eventco-offerings.json").read_bytes()


def test_offerings_from_an_api_are_refused(tmp_path, folder):
    w = api_world(tmp_path, folder, [offerings_json()])
    try:
        info = next(f for f in get(w, "/api/knowledge")["files"] if f["name"] == "offerings.yaml")
        assert info["from_api"] and not info["exists"]

        r = put(w, "offerings.yaml", "[]\n", info["revision"])

        assert r.status_code == 409
        assert r.json()["error"]["code"] == "offerings_from_api"
        assert "offerings_url" in r.json()["error"]["message"]
        assert not (folder / "offerings.yaml").exists()
    finally:
        w.engine.dispose()


def test_offerings_that_change_at_the_api_send_the_event_with_no_files(tmp_path, folder):
    first = offerings_json()
    data = json.loads(first)
    data[0]["name"] = data[0]["name"] + " (moved)"
    w = api_world(tmp_path, folder, [first, json.dumps(data).encode()])
    try:
        before = w.holder.current.version

        w.holder.refresh()
        w.holder.refresh()  # the same offerings again: no new version, no event

        assert w.holder.current.version != before
        [event] = changed_events(w)
        assert event["data"] == {"version": w.holder.current.version, "files": [], "how": "refresh"}
    finally:
        w.engine.dispose()


def test_an_unknown_file_is_404(world):
    r = put(world, "secrets.env", "x", "y")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "unknown_file"


# ---------------------------------------------------------------- versions, reload, refresh


def test_versions_are_listed_read_and_restored(world, folder):
    original = (folder / "faqs.yaml").read_text()
    put(world, "faqs.yaml", FAQ, revision(world, "faqs.yaml"))

    listed = get(world, "/api/knowledge/versions")["versions"]
    assert [(v["how"], v["live"]) for v in listed] == [("save", True), ("start", False)]
    first = get(world, f"/api/knowledge/versions/{listed[1]['id']}")
    assert first["files"]["faqs.yaml"] == original

    r = world.client.post(f"/api/knowledge/versions/{listed[1]['id']}/restore", headers=AUTH)

    assert r.status_code == 200, r.text
    assert (folder / "faqs.yaml").read_text() == original
    newest = get(world, "/api/knowledge/versions")["versions"][0]
    assert (newest["how"], newest["live"], newest["changed"]) == ("restore", True, ["faqs.yaml"])
    assert r.json()["version"] == world.holder.current.version
    assert world.client.get("/api/knowledge/versions/999", headers=AUTH).status_code == 404


def test_reload_reads_the_folder_again(world, folder):
    (folder / "faqs.yaml").write_text(FAQ)

    r = world.client.post("/api/knowledge/reload", headers=AUTH)

    assert r.status_code == 200, r.text
    assert [f.id for f in world.holder.current.faqs] == ["parking"]
    assert versions(world)[-1].how == "reload"


def test_a_reload_that_fails_keeps_the_live_version(world, folder):
    version = world.holder.current.version
    (folder / "faqs.yaml").write_text("- id: x\n")

    r = world.client.post("/api/knowledge/reload", headers=AUTH)

    assert r.status_code == 422
    assert r.json()["error"]["problems"]
    assert world.holder.current.version == version


def test_refresh_without_credentials_is_refused(world):
    r = world.client.post("/api/knowledge/templates/refresh", headers=AUTH)

    assert r.status_code == 409
    assert r.json()["error"]["code"] == "no_credentials"
    assert "WHATSAPP_ACCESS_TOKEN" in r.json()["error"]["message"]


def test_refresh_reads_the_templates(tmp_path, folder):
    source = FakeSource(hello())
    w = make_world(tmp_path, folder, source)
    try:
        r = w.client.post("/api/knowledge/templates/refresh", headers=AUTH)

        assert r.status_code == 200, r.text
        assert r.json()["added"] == ["hello (en)"]
        assert r.json()["version"] == w.holder.current.version
        assert source.calls == 1
        [event] = changed_events(w)
        assert event["data"]["files"] == ["templates.yaml"]
    finally:
        w.engine.dispose()


def test_a_failed_refresh_is_502(tmp_path, folder):
    w = make_world(tmp_path, folder, FakeSource(fails_with="refused"))
    try:
        r = w.client.post("/api/knowledge/templates/refresh", headers=AUTH)
        assert r.status_code == 502
        assert r.json()["error"]["code"] == "fetch_failed"
    finally:
        w.engine.dispose()


# ---------------------------------------------------------------- the event


def test_the_event_is_sent_once_per_change(world, folder):
    put(world, "faqs.yaml", FAQ, revision(world, "faqs.yaml"))
    # The same files again: no new version, no event.
    world.client.post("/api/knowledge/reload", headers=AUTH)
    world.client.post(
        "/knowledge/edit",
        data={
            "file": "faqs.yaml",
            "content": FAQ.replace("free", "paid"),
            "opened": revision(world, "faqs.yaml"),
        },
    )

    events = changed_events(world)

    assert [(e["data"]["how"], e["data"]["files"]) for e in events] == [
        ("save", ["faqs.yaml"]),
        ("save", ["faqs.yaml"]),
    ]
    assert events[-1]["data"]["version"] == world.holder.current.version
    assert all(e["lead"] is None and e["type"] == "knowledge.changed" for e in events)


def test_the_routes_need_a_key(world):
    assert world.client.get("/api/knowledge").status_code == 401
    r = world.client.put("/api/knowledge/files/faqs.yaml", json={"text": "x", "revision": "y"})
    assert r.status_code == 401
    assert world.client.post("/api/knowledge/reload").status_code == 401
