"""Offerings sent by the business's own system (BW-130): `PUT /api/offerings` replaces the
folder's offerings (offerings.yaml or offerings_url) until `DELETE`, kept in the database."""

import json
import shutil
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select
from world import EVENTCO, World, result

from wingman_leads.core import lead_offerings
from wingman_leads.core.live import cursor
from wingman_leads.db.models import Event, Lead, SentOfferings
from wingman_leads.knowledge.holder import OFFERINGS_SENT, KnowledgeHolder, KnowledgeRepo
from wingman_leads.knowledge.loader import FILES, file_version
from wingman_leads.knowledge.offerings_api import OfferingsApi
from wingman_leads.knowledge.sent_offerings import SentOfferingsStore

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
URL = "https://shop.example.com/api/offerings"
SAMPLE = (EVENTCO.parent / "api" / "eventco-offerings.json").read_bytes()

EV2 = {
    "id": "ev2",
    "name": "Sunday Brunch, Juhu",
    "status": "upcoming",
    "starts_at": "2026-12-27T11:00",
    "location": "Sea Shell Cafe, Juhu",
    "price": 1800,
    "payment_link": "https://pay.example.com/ev2",
    "details": "A long brunch for about 20 guests.",
}
EV1, EV0 = json.loads(SAMPLE)  # ev1 stays: path.yaml maps an ad to it
SENT = [EV1, EV2, EV0]


class Endpoint:
    """offerings_url's stub: counts the fetches."""

    def __init__(self):
        self.status = 200
        self.calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return httpx.Response(self.status, content=SAMPLE)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, copy)
    return copy


@pytest.fixture
def world(tmp_path, folder):
    w = World(tmp_path, holder=KnowledgeHolder(folder), api_key=KEY, events=True)
    w.login()
    yield w
    w.engine.dispose()


@pytest.fixture
def endpoint() -> Endpoint:
    return Endpoint()


def url_folder(folder: Path) -> Path:
    (folder / "offerings.yaml").unlink()
    with (folder / "settings.yaml").open("a") as f:
        f.write(f"offerings_url: {URL}\n")
    return folder


def url_api(tmp_path: Path, endpoint: Endpoint) -> OfferingsApi:
    client = httpx.Client(transport=httpx.MockTransport(endpoint.handler))
    return OfferingsApi(client=client, saved_copy=tmp_path / "data" / "offerings.json")


@pytest.fixture
def url_world(tmp_path, folder, endpoint):
    holder = KnowledgeHolder(url_folder(folder), url_api(tmp_path, endpoint))
    w = World(tmp_path, holder=holder, api_key=KEY, events=True)
    w.login()
    yield w
    w.engine.dispose()


def send(world, offerings, status=200):
    r = world.client.put("/api/offerings", json={"offerings": offerings}, headers=AUTH)
    assert r.status_code == status, r.text
    return r.json()


def changed_events(world) -> list[dict]:
    with world.factory() as session:
        rows = session.scalars(select(Event).where(Event.type == "knowledge.changed")).all()
        return [row.payload["data"] for row in rows]


def test_put_makes_them_live_and_the_next_draft_cites_them(world):
    before = world.holder.current.version

    out = send(world, SENT)

    assert out["source"] == "api"
    assert [o["id"] for o in out["offerings"]] == ["ev1", "ev2", "ev0"]
    assert out["version"] == world.holder.current.version != before
    assert get_offerings(world)["source"] == "api"

    world.inbound()
    (draft_id,) = world.draft(result(reply="The Juhu brunch is ₹1800.", citations=["offering:ev2"]))
    draft = world.draft_row(draft_id)
    assert draft.check_failures == []
    assert draft.knowledge_version == world.holder.current.version


def get_offerings(world) -> dict:
    r = world.client.get("/api/offerings", headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def test_get_says_where_the_offerings_come_from(world, url_world):
    assert get_offerings(world)["source"] == "file"
    assert get_offerings(world)["sent_at"] is None
    assert get_offerings(url_world)["source"] == "url"
    send(world, SENT)
    assert get_offerings(world)["sent_at"] is not None


def test_offerings_that_fail_a_check_are_422_and_change_nothing(world):
    before = world.holder.current.version

    out = send(world, [EV1, {"id": "ev2", "status": "upcoming"}], status=422)

    assert out["error"]["code"] == "invalid_request"
    assert any("'name'" in p["problem"] for p in out["error"]["problems"])
    assert world.holder.current.version == before
    assert get_offerings(world)["source"] == "file"
    with world.factory() as session:
        assert session.scalar(select(func.count()).select_from(SentOfferings)) == 0


def test_a_body_without_a_list_of_offerings_is_422(world):
    r = world.client.put("/api/offerings", json={"offerings": "ev2"}, headers=AUTH)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_request"


def test_the_same_list_twice_is_one_version_change(world):
    send(world, SENT)
    version = world.holder.current.version
    # Key order and spacing don't make it another list.
    again = world.client.put(
        "/api/offerings",
        content=json.dumps({"offerings": [EV1, dict(reversed(EV2.items())), EV0]}, indent=2),
        headers={**AUTH, "Content-Type": "application/json"},
    )

    assert again.status_code == 200
    assert again.json()["version"] == version
    sent = [e for e in changed_events(world) if e["how"] == "sent"]
    assert len(sent) == 1
    assert sent[0] == {"version": version, "files": [], "how": "sent"}


def test_offerings_url_isnt_fetched_while_sent_offerings_are_set(url_world, endpoint):
    send(url_world, SENT)
    calls = endpoint.calls

    url_world.holder.refresh()
    assert url_world.client.post("/api/knowledge/reload", headers=AUTH).status_code == 200

    assert endpoint.calls == calls
    assert [o.id for o in url_world.holder.current.offerings] == ["ev1", "ev2", "ev0"]


def test_offerings_yaml_next_to_offerings_url_is_fine_while_sent(url_world, folder):
    send(url_world, SENT)
    shutil.copy(EVENTCO / "offerings.yaml", folder / "offerings.yaml")

    r = url_world.client.post("/api/knowledge/reload", headers=AUTH)

    assert r.status_code == 200, r.text
    assert [o.id for o in url_world.holder.current.offerings] == ["ev1", "ev2", "ev0"]


def test_a_restart_starts_with_the_sent_offerings_without_calling_anything(
    tmp_path, url_world, folder, endpoint
):
    out = send(url_world, SENT)
    calls = endpoint.calls

    restarted = KnowledgeHolder(
        folder, url_api(tmp_path, endpoint), sent=SentOfferingsStore(url_world.factory)
    )

    assert endpoint.calls == calls
    assert [o.id for o in restarted.current.offerings] == ["ev1", "ev2", "ev0"]
    assert restarted.current.version == out["version"]
    assert restarted.offerings_source == "api"


def test_reload_save_and_restore_keep_the_sent_offerings(world, folder):
    send(world, SENT)
    faqs = (folder / "faqs.yaml").read_bytes()

    saved = world.holder.save("faqs.yaml", faqs + b"\n# a comment\n", file_version(faqs))
    assert saved.ok, saved.errors
    assert world.holder.reload().ok
    restored = world.holder.restore(
        {n: (folder / n).read_text() for n in FILES if (folder / n).exists()}
    )
    assert restored.ok, restored.errors

    assert [o.id for o in world.holder.current.offerings] == ["ev1", "ev2", "ev0"]


def test_a_repo_sync_keeps_the_sent_offerings(tmp_path, folder):
    files = {n: (EVENTCO / n).read_bytes() for n in FILES if (EVENTCO / n).exists()}
    repo = FakeRepo(files)
    w = World(tmp_path, holder=KnowledgeHolder(folder, repo=KnowledgeRepo(repo)), api_key=KEY)
    send(w, SENT)
    repo.push("c2", {**files, "faqs.yaml": files["faqs.yaml"] + b"\n# a comment\n"})

    synced = w.holder.sync()

    assert synced.ok, synced.errors
    assert w.holder.live_commit == "c2"
    assert [o.id for o in w.holder.current.offerings] == ["ev1", "ev2", "ev0"]
    w.engine.dispose()


class FakeRepo:
    repo = "acme/knowledge"

    def __init__(self, files):
        self.commits = {"c1": dict(files)}
        self.current = "c1"

    def push(self, commit, files):
        self.commits[commit] = dict(files)
        self.current = commit

    def head(self, branch):
        return self.current

    def files_at(self, commit, folder, names):
        return dict(self.commits[commit])


def test_delete_goes_back_to_the_folders_offerings(world):
    folder_version = world.holder.current.version
    send(world, SENT)

    r = world.client.delete("/api/offerings", headers=AUTH)

    assert r.status_code == 200, r.text
    assert r.json()["source"] == "file"
    assert world.holder.current.version == folder_version
    assert [o.id for o in world.holder.current.offerings] == ["ev1", "ev0"]
    assert [e["how"] for e in changed_events(world)][-1] == "sent"
    with world.factory() as session:
        assert session.scalar(select(func.count()).select_from(SentOfferings)) == 0


def test_delete_is_refused_when_the_folders_offerings_dont_pass(url_world, endpoint):
    send(url_world, SENT)
    endpoint.status = 500

    r = url_world.client.delete("/api/offerings", headers=AUTH)

    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "folder_offerings_fail"
    assert r.json()["error"]["problems"]
    assert url_world.holder.offerings_source == "api"


def test_delete_with_nothing_sent_changes_nothing(world):
    version = world.holder.current.version
    r = world.client.delete("/api/offerings", headers=AUTH)
    assert r.status_code == 200
    assert r.json()["source"] == "file"
    assert world.holder.current.version == version


def test_a_lead_on_an_offering_a_put_removes_falls_back_as_for_a_refresh(world):
    world.inbound()
    with world.factory() as session:
        lead = session.scalars(select(Lead)).one()
        lead_offerings.choose(session, lead.id, "ev0", world.holder.current, world.clock())
        session.commit()
        lead_id = lead.id

    send(world, [EV1, EV2])

    with world.factory() as session:
        link = lead_offerings.current(session, lead_id, world.holder.current)
    assert link.offering_id == "ev1"
    assert link.how == "current"


def test_the_editor_wont_save_offerings_yaml_while_sent(world, folder):
    send(world, SENT)
    content = (folder / "offerings.yaml").read_bytes()

    refused = world.holder.save("offerings.yaml", content + b"\n", file_version(content))
    r = world.client.get("/api/knowledge/files/offerings.yaml", headers=AUTH)

    assert not refused.ok and refused.errors == [OFFERINGS_SENT]
    assert r.json()["from_api"] is True
    page = world.client.get("/knowledge/edit?file=offerings.yaml").text
    assert "sent by your system" in page
    assert 'name="content"' not in page
    form = world.client.get("/knowledge/form?file=offerings.yaml").text
    assert 'id="offerings-sent"' in form
    assert 'action="/knowledge/form' not in form


def test_the_pages_say_the_offerings_were_sent(world):
    send(world, SENT)

    settings = world.client.get("/settings").text
    knowledge = world.client.get("/knowledge").text

    assert 'id="offerings-sent"' in settings and "sent by your system" in settings
    assert 'id="offerings-sent"' in knowledge and "ignored" in knowledge
    assert "Sunday Brunch, Juhu" in knowledge


def test_a_put_moves_the_live_cursor(world):
    with world.factory() as session:
        before = cursor(session)
    send(world, SENT)
    with world.factory() as session:
        assert cursor(session) != before


def test_the_offerings_routes_need_a_key(world):
    assert world.client.get("/api/offerings").status_code == 401
    assert world.client.put("/api/offerings", json={"offerings": [EV2]}).status_code == 401
    assert world.client.delete("/api/offerings").status_code == 401


def test_a_kept_list_that_didnt_go_live_is_forgotten_by_delete(tmp_path, world, folder):
    """Codex on #119: a list that failed at start must not come back after DELETE."""
    send(world, SENT)
    store = SentOfferingsStore(world.factory)
    path = folder / "path.yaml"
    original = path.read_bytes()
    path.write_bytes(original.replace(b"offering: ev1", b"offering: ev9"))  # fits neither
    (folder / "offerings.yaml").write_bytes(
        (folder / "offerings.yaml").read_bytes().replace(b"id: ev1", b"id: ev9")
    )
    restarted = KnowledgeHolder(folder, sent=store)
    assert restarted.offerings_source == "file" and restarted.sent_problems

    assert restarted.clear_offerings().ok

    assert store.load() is None and restarted.sent_problems == []
    path.write_bytes(original)
    shutil.copy(EVENTCO / "offerings.yaml", folder / "offerings.yaml")
    assert KnowledgeHolder(folder, sent=store).offerings_source == "file"


def test_a_repo_start_that_falls_back_to_the_folder_keeps_the_sent_list(tmp_path, folder):
    """Codex on #119: a broken file in the repo mustn't cost the folder its sent offerings."""
    w = World(tmp_path, holder=KnowledgeHolder(folder), api_key=KEY)
    send(w, SENT)
    (folder / "offerings.yaml").unlink()  # the folder relies on the sent list
    files = {n: (EVENTCO / n).read_bytes() for n in FILES if (EVENTCO / n).exists()}
    repo = FakeRepo({**files, "faqs.yaml": b"- id: [broken\n"})

    holder = KnowledgeHolder(folder, repo=KnowledgeRepo(repo), sent=SentOfferingsStore(w.factory))

    assert holder.live_commit is None  # started on the folder
    assert holder.offerings_source == "api"
    assert [o.id for o in holder.current.offerings] == ["ev1", "ev2", "ev0"]
    w.engine.dispose()
