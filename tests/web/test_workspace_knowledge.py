"""Each workspace's own knowledge (BW-122): its folder or repo, offerings, versions and draft, and
nothing of another's."""

import hashlib
import hmac
import json
import shutil
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from github_fake import GitHub
from sqlalchemy import select
from world import EVENTCO, World, result

from wingman_leads.assistant.claude import ClaudeClient
from wingman_leads.assistant.prompt import PROMPT_VERSION
from wingman_leads.assistant.schema import DraftOutcome
from wingman_leads.core import api_keys
from wingman_leads.core.draft_try import try_draft
from wingman_leads.core.settings_changes import Who
from wingman_leads.core.workspace_settings import InvalidSettings
from wingman_leads.db.base import Base, make_engine, utcnow
from wingman_leads.db.models import (
    Draft,
    Event,
    KnowledgeDraft,
    KnowledgePull,
    KnowledgeVersion,
    Lead,
    Message,
    Workspace,
)
from wingman_leads.knowledge.github import GitHubClient
from wingman_leads.knowledge.holder import RefreshThread, SyncThread
from wingman_leads.knowledge.loader import FILES
from wingman_leads.knowledge.offerings_api import OfferingsApi
from wingman_leads.knowledge.workspaces import EachWorkspace
from wingman_leads.settings import Settings
from wingman_leads.web import app as web_app
from wingman_leads.web.app import build_deps, create_app

KEY = "wk_test_0123456789abcdef0123456789abcdef"
ACME, ZEN = 2, 3
SLUGS = {ACME: "acme", ZEN: "zen"}
OLD, NEW = "limited street parking", "Paid parking at the venue"
HOOK_SECRETS = {ACME: "a" * 40, ZEN: "z" * 40}
API_OFFERINGS = EVENTCO.parent / "api" / "eventco-offerings.json"


def files_of(slug: str) -> dict[str, bytes]:
    """The example's files, with offerings of the workspace's own."""
    found = {n: (EVENTCO / n).read_bytes() for n in FILES if (EVENTCO / n).exists()}
    for old, new in (("ev1", f"{slug}1"), ("ev0", f"{slug}0"), ("Saturday Mixer", f"{slug} Mixer")):
        found = {n: content.replace(old.encode(), new.encode()) for n, content in found.items()}
    return found


def write_folder(folder, slug: str) -> None:
    folder.mkdir(parents=True)
    for name, content in files_of(slug).items():
        (folder / name).write_bytes(content)


@pytest.fixture
def world(tmp_path):
    w = World(
        tmp_path,
        api_key=KEY,
        events=True,
        settings={
            "knowledge_root": tmp_path / "workspaces",
            "offerings_saved_copy": tmp_path / "data" / "offerings.json",
            "wingman_secrets_key": Fernet.generate_key().decode(),
        },
    )
    w.root, w.keys = tmp_path / "workspaces", {1: KEY}
    with w.factory() as session:
        session.add(Workspace(id=1, slug="default", name="Default", status="active"))
        for id, slug in SLUGS.items():
            session.add(Workspace(id=id, slug=slug, name=slug, status="active"))
        session.commit()
        for id in SLUGS:
            w.keys[id] = api_keys.create(session, id, "own", w.clock())[1]
    w.deps = w.client.app.state.deps
    yield w
    w.deps.holders.stop()
    w.engine.dispose()


@pytest.fixture
def folders(world):
    for slug in SLUGS.values():
        write_folder(world.root / slug, slug)
    return world


def call(world, workspace_id, method, path, **kwargs):
    headers = {"Authorization": f"Bearer {world.keys[workspace_id]}"}
    return world.client.request(method, f"/api{path}", headers=headers, **kwargs)


def save_settings(world, workspace_id, **changes):
    with world.factory() as session:
        world.settings.save(session, workspace_id, changes, who=Who("host"), now=utcnow())


def edit(world, workspace_id, old=OLD, new=NEW):
    path = "/knowledge/files/faqs.yaml"
    was = call(world, workspace_id, "get", path).json()
    assert old in was["text"]
    body = {"text": was["text"].replace(old, new, 1), "revision": was["revision"]}
    return call(world, workspace_id, "put", path, json=body)


def offerings(world, workspace_id) -> list[str]:
    return sorted(o.id for o in world.deps.holders.get(workspace_id).current.offerings)


def state(world, workspace_id) -> tuple:
    """A workspace's files on disk, live version and version list."""
    folder = world.root / SLUGS[workspace_id]
    return (
        {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()},
        call(world, workspace_id, "get", "/knowledge").json()["version"],
        call(world, workspace_id, "get", "/knowledge/versions").json(),
    )


def wait_for(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    return condition()


# ---------------------------------------------------------------- folders


def test_each_workspace_answers_from_its_own_folder(folders):
    for id, slug in ((1, "ev"), (ACME, "acme"), (ZEN, "zen")):
        text = call(folders, id, "get", "/knowledge/entries").text
        shown = [s for s in ("ev", "acme", "zen") if f"offering:{s}1" in text]
        assert shown == [slug]
    versions = {call(folders, id, "get", "/knowledge").json()["version"] for id in folders.keys}
    assert len(versions) == 3


def add_draft(session, workspace_id, cited) -> int:
    lead = Lead(
        workspace_id=workspace_id,
        channel="simulator",
        external_id=f"asks-{cited}",
        last_inbound_at=utcnow(),
    )
    session.add(lead)
    session.flush()
    asked = Message(
        workspace_id=workspace_id,
        lead_id=lead.id,
        channel="simulator",
        external_id=f"m-{cited}",
        direction="in",
        kind="text",
        body="How much?",
        sender="lead",
    )
    session.add(asked)
    session.flush()
    draft = Draft(
        workspace_id=workspace_id,
        lead_id=lead.id,
        categories=["price"],
        reply="It is ₹1500.",
        citations=[f"offering:{cited}1"],
        model="claude-haiku-5-5",
        prompt_version="p1",
        knowledge_version="k1",
        covers_up_to_message_id=asked.id,
    )
    session.add(draft)
    session.flush()
    return draft.id


def test_a_draft_is_checked_against_its_own_workspaces_offerings(folders):
    pairs = [(id, cited) for id in SLUGS for cited in SLUGS.values()]
    with folders.factory() as session:
        ids = {pair: add_draft(session, *pair) for pair in pairs}
        session.commit()

    for id, cited in pairs:
        r = call(folders, id, "get", f"/drafts/{ids[id, cited]}")
        assert r.status_code == 200, r.text
        assert (r.json()["checks_now"] == []) == (SLUGS[id] == cited), r.text


def test_one_whose_knowledge_is_broken_is_not_ready_and_the_others_work(folders):
    broken = folders.root / "acme" / "faqs.yaml"
    good = broken.read_bytes()
    broken.write_text("- id: [")

    for path in ("/leads", "/knowledge", "/offerings", "/settings"):
        r = call(folders, ACME, "get", path)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "knowledge_not_ready"
        assert any("faqs.yaml" in p for p in r.json()["error"]["problems"])
    # What needs no knowledge still answers it.
    assert call(folders, ACME, "get", "/usage").status_code == 200
    for id in (1, ZEN):
        assert call(folders, id, "get", "/leads").status_code == 200
        assert call(folders, id, "get", "/knowledge").status_code == 200

    # Put right on disk, Reload makes it ready at once.
    assert call(folders, ACME, "post", "/knowledge/reload").status_code == 409
    broken.write_bytes(good)
    assert call(folders, ACME, "post", "/knowledge/reload").status_code == 200
    assert offerings(folders, ACME) == ["acme0", "acme1"]


def test_save_reload_and_restore_are_one_workspaces_only(folders):
    zen, default = state(folders, ZEN), folders.holder.current
    first = call(folders, ACME, "get", "/knowledge/versions").json()["versions"][0]

    assert edit(folders, ACME).status_code == 200
    faqs = folders.root / "acme" / "faqs.yaml"
    assert NEW in faqs.read_text()
    assert state(folders, ZEN) == zen and folders.holder.current is default

    faqs.write_text(faqs.read_text().replace(NEW, "Free parking"))
    assert call(folders, ACME, "post", "/knowledge/reload").status_code == 200
    restored = call(folders, ACME, "post", f"/knowledge/versions/{first['id']}/restore")
    assert restored.status_code == 200, restored.text
    assert OLD in faqs.read_text()
    assert len(call(folders, ACME, "get", "/knowledge/versions").json()["versions"]) == 4
    assert state(folders, ZEN) == zen and folders.holder.current is default
    # Another's version is nobody's here.
    theirs = zen[2]["versions"][0]["id"]
    assert call(folders, ACME, "post", f"/knowledge/versions/{theirs}/restore").status_code == 404


def test_knowledge_events_are_the_workspaces_own(folders):
    def of_others():
        with folders.factory() as session:
            rows = session.scalars(select(Event)).all()
            return [(e.workspace_id, e.type) for e in rows if e.workspace_id != 1]

    offerings(folders, ZEN)
    assert edit(folders, ACME).status_code == 200
    assert of_others() == []  # neither has an events address

    save_settings(folders, ACME, events_url="https://acme.example.com/e", events_secret="e" * 40)
    assert edit(folders, ACME, NEW, OLD).status_code == 200
    assert (ACME, "knowledge.changed") in of_others()
    assert {id for id, _ in of_others()} == {ACME}
    with folders.factory() as session:
        assert set(session.scalars(select(KnowledgeVersion.workspace_id))) == {1, ACME, ZEN}


def test_knowledge_events_go_to_an_address_set_over_the_api_alone(folders):
    """PR #141 review: `PUT /api/integration`, with nothing in the workspace's settings, turns its
    knowledge events on too."""

    def of_acme():
        with folders.factory() as session:
            return [e.type for e in session.scalars(select(Event)) if e.workspace_id == ACME]

    body = {"relay": None, "events": {"url": "https://acme.example.com/e", "secret": "e" * 40}}
    assert call(folders, ACME, "put", "/integration", json=body).status_code == 200
    assert edit(folders, ACME).status_code == 200
    assert "knowledge.changed" in of_acme()


def test_settings_events_go_to_an_address_set_over_the_api_alone(folders):
    world = folders

    def of_acme():
        with world.factory() as session:
            return [e.type for e in session.scalars(select(Event)) if e.workspace_id == ACME]

    body = {"relay": None, "events": {"url": "https://acme.example.com/e", "secret": "e" * 40}}
    assert call(world, ACME, "put", "/integration", json=body).status_code == 200
    put = call(world, ACME, "put", "/settings/reply-wait", json={"seconds": 7})
    assert put.status_code == 200, put.text
    assert "settings.changed" in of_acme()


def test_the_default_workspaces_refresh_and_sync_stop_while_it_is_suspended(world):
    """PR #141 review: its threads take `deps.holder` directly, so they ask themselves."""
    assert world.deps.default_active()
    with world.factory() as session:
        session.get(Workspace, 1).status = "suspended"
        session.commit()
    assert not world.deps.default_active()

    calls = []
    holder = SimpleNamespace(
        refresh=lambda: calls.append("refresh"),
        sync=lambda: calls.append("sync"),
        repo=object(),
        drafts=None,
    )
    refresher = RefreshThread(holder, 0.01, running=world.deps.default_active)
    syncer = SyncThread(holder, 0.01, settle=0.01, running=world.deps.default_active)
    refresher.start()
    syncer.start()
    try:
        time.sleep(0.2)
        assert calls == []
        with world.factory() as session:
            session.get(Workspace, 1).status = "active"
            session.commit()
        assert wait_for(lambda: {"refresh", "sync"} <= set(calls))
    finally:
        refresher.stop()
        syncer.stop()


def test_offerings_sent_for_one_are_not_anothers(folders):
    listed = json.loads(API_OFFERINGS.read_text())
    listed[0]["id"] = "acme1"
    listed = listed[:1]
    zen = state(folders, ZEN)

    r = call(folders, ACME, "put", "/offerings", json={"offerings": listed})

    assert r.status_code == 200, r.text
    assert offerings(folders, ACME) == ["acme1"]
    assert offerings(folders, 1) == ["ev0", "ev1"] and state(folders, ZEN) == zen
    folders.deps.holders.drop(ACME)  # built again, as after a restart
    assert offerings(folders, ACME) == ["acme1"]


def test_an_offerings_url_that_fails_keeps_that_workspaces_last_copy(folders, monkeypatch):
    up, asked = set(SLUGS.values()), set()

    def answer(request: httpx.Request) -> httpx.Response:
        slug = request.url.host.split(".")[0]
        asked.add((slug, request.headers.get("Authorization")))
        if slug not in up:
            return httpx.Response(500)
        listed = json.loads(API_OFFERINGS.read_text())
        listed[0]["id"] = f"{slug}1"
        return httpx.Response(200, json=listed[:1])

    client = httpx.Client(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(web_app, "OfferingsApi", lambda **k: OfferingsApi(client=client, **k))
    for id, slug in SLUGS.items():
        folder = folders.root / slug
        (folder / "offerings.yaml").unlink()
        with (folder / "settings.yaml").open("a") as f:
            f.write(f"offerings_url: https://{slug}.example.com/offerings\n")
        save_settings(folders, id, offerings_api_token=f"token-of-{slug}")
        assert offerings(folders, id) == [f"{slug}1"]
    assert asked == {(slug, f"Bearer token-of-{slug}") for slug in SLUGS.values()}

    # Fetched again regularly (BW-124), each from its own address.
    asked.clear()
    for id in folders.deps.others():
        folders.deps.holders.refresh(id)
    assert {slug for slug, _ in asked} == set(SLUGS.values())

    up.discard("acme")
    copy = folders.root.parent / "data" / "offerings.zen.json"
    kept = copy.read_bytes()
    folders.deps.holders.get(ACME).refresh()
    assert offerings(folders, ACME) == ["acme1"]
    folders.deps.holders.drop(ACME)  # built again with its API down: from its own copy
    assert offerings(folders, ACME) == ["acme1"]
    assert offerings(folders, ZEN) == ["zen1"] and copy.read_bytes() == kept


def test_a_change_of_settings_rebuilds_only_that_workspaces_holder(folders):
    acme, zen = folders.deps.holders.get(ACME), folders.deps.holders.get(ZEN)

    save_settings(folders, ACME, wingman_effort="low")
    assert folders.deps.holders.get(ACME) is acme
    save_settings(folders, ACME, offerings_api_token="another-token")

    assert folders.deps.holders.get(ACME) is not acme
    assert folders.deps.holders.get(ZEN) is zen and folders.deps.holder is folders.holder
    # The old one changes nothing any more.
    text, opened = acme.read_file("faqs.yaml")
    assert not acme.save("faqs.yaml", text.replace(OLD.encode(), NEW.encode()), opened).ok
    assert (folders.root / "acme" / "faqs.yaml").read_bytes() == text


def test_a_folder_setting_is_refused_for_another_workspace(world):
    with pytest.raises(InvalidSettings, match="KNOWLEDGE_ROOT"):
        save_settings(world, ACME, knowledge_dir="/etc")


# ---------------------------------------------------------------- repos


class Echo:
    """Drafts by citing the current offering of the knowledge it is given."""

    def draft(self, k, history, now, offering_id=None, missing=None, status=None):
        cited = next(o.id for o in k.offerings if o.status == "current")
        return DraftOutcome(
            result=result(reply="See you there.", citations=[f"offering:{cited}"]),
            error=None,
            model="claude-haiku-5-5",
            prompt_version=PROMPT_VERSION,
            input_tokens=1,
            output_tokens=1,
        )


@pytest.fixture
def repos(world, monkeypatch):
    """Both workspaces on a repo of their own, each with its own token and webhook secret."""
    world.hubs = {
        id: GitHub(files_of(slug), repo=f"{slug}/knowledge", token=f"github_pat_{slug}")
        for id, slug in SLUGS.items()
    }
    by_repo = {hub.repo: hub for hub in world.hubs.values()}

    def client(repo, token):
        transport = httpx.MockTransport(by_repo[repo])
        return GitHubClient(repo, token, client=httpx.Client(transport=transport))

    monkeypatch.setattr(web_app, "GitHubClient", client)
    world.deps.holders._settle = 0
    for id, hub in world.hubs.items():
        save_settings(
            world,
            id,
            knowledge_repo=hub.repo,
            knowledge_github_token=hub.token,
            knowledge_webhook_secret=HOOK_SECRETS[id],
        )
    return world


def deliver(world, event, repo, secret, **data):
    body = json.dumps({"repository": {"full_name": repo}, **data}).encode()
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": event, "X-Hub-Signature-256": f"sha256={signature}"}
    return world.client.post("/webhooks/github", content=body, headers=headers)


def live_commit(world, workspace_id):
    return world.deps.holders.get(workspace_id).live_commit


def test_each_drafts_from_its_own_repo_and_cites_only_its_own(repos):
    for id, slug in SLUGS.items():
        assert edit(repos, id).status_code == 200
        # Not through the API, which refuses it until a workspace has a drafter of its own.
        holder = repos.deps.holders.get(id)
        tried = try_draft(holder, repos.factory, Echo(), utcnow(), message="Hi", workspace_id=id)
        assert tried.live.citations == tried.draft.citations == [f"offering:{slug}1"]
    with repos.factory() as session:
        assert sorted(session.scalars(select(KnowledgeDraft.workspace_id))) == [ACME, ZEN]

    assert call(repos, ACME, "delete", "/knowledge/draft").status_code == 204
    with repos.factory() as session:
        assert session.scalars(select(KnowledgeDraft.workspace_id)).all() == [ZEN]
    assert "wingman/draft" in repos.hubs[ZEN].refs


def test_trying_a_draft_never_uses_the_default_workspaces_drafter(repos):
    calls = []
    repos.deps.drafter = SimpleNamespace(draft=lambda *a, **k: calls.append(a))
    # The default workspace is on a key of its own, and the host has none to lend.
    repos.deps.claude = ClaudeClient(SimpleNamespace(), "own")
    assert edit(repos, ACME).status_code == 200

    r = call(repos, ACME, "post", "/knowledge/draft/try", json={"message": "Hi"})

    # Handed to a person on both sides, as with no Claude.
    assert r.status_code == 200, r.text
    assert calls == []
    assert r.json()["live"]["needs_person"] and r.json()["draft"]["needs_person"]


def test_trying_a_draft_past_the_months_budget_is_refused(repos):
    calls = []
    repos.deps.host_claude = SimpleNamespace(
        beta=SimpleNamespace(messages=SimpleNamespace(create=lambda **k: calls.append(k)))
    )
    save_settings(repos, ACME, host_key_monthly_cap_usd=0)
    assert edit(repos, ACME).status_code == 200

    r = call(repos, ACME, "post", "/knowledge/draft/try", json={"message": "Hi"})

    assert r.status_code == 409 and calls == []
    assert r.json()["error"]["code"] == "budget_reached"


def suspend(world, workspace_id):
    with world.factory() as session:
        session.get(Workspace, workspace_id).status = "suspended"
        session.commit()


def test_each_active_workspaces_repo_is_checked_with_no_webhook(repos):
    """BW-124: every KNOWLEDGE_SYNC_SECONDS; a suspended one's isn't."""
    for id in SLUGS:
        assert live_commit(repos, id) == "a" * 40
    suspend(repos, ZEN)
    for id, slug in SLUGS.items():
        repos.hubs[id].push("b" * 40, files_of(slug))
    checks = EachWorkspace(
        "test-sync", 0.02, repos.deps.others, lambda id: web_app.sync_repo(repos.deps, id)
    )
    checks.start()
    try:
        assert wait_for(lambda: live_commit(repos, ACME) == "b" * 40)
    finally:
        checks.stop()
    assert live_commit(repos, ZEN) == "a" * 40


def test_a_merged_pull_request_syncs_only_its_own_workspace(repos):
    for id in SLUGS:
        assert edit(repos, id).status_code == 200
        assert call(repos, id, "post", "/knowledge/draft/publish").status_code == 201
    merged = repos.hubs[ACME].merge(101)
    repos.hubs[ZEN].push("b" * 40, files_of("zen"))
    default = repos.holder.current

    r = deliver(repos, "pull_request", "Acme/Knowledge", HOOK_SECRETS[ACME], action="closed")

    assert (r.status_code, r.text) == (202, "Check queued")

    def pulls():
        with repos.factory() as session:
            return {p.workspace_id: p.state for p in session.scalars(select(KnowledgePull))}

    assert wait_for(lambda: live_commit(repos, ACME) == merged)
    assert wait_for(lambda: pulls()[ACME] == "merged")
    assert pulls()[ZEN] == "open"
    assert live_commit(repos, ZEN) == "a" * 40 and repos.holder.current is default
    # The Knowledge page is the default workspace's: it says nothing of this delivery.
    assert repos.client.app.state.github_delivery is None


def test_a_suspended_workspaces_repo_is_not_synced_when_github_wakes_it(repos):
    """PR #141 review: a webhook's wake skips the active-workspace list, so the syncer asks."""

    def set_status(status):
        with repos.factory() as session:
            session.get(Workspace, ACME).status = status
            session.commit()

    assert live_commit(repos, ACME) == "a" * 40  # built before the push
    set_status("suspended")
    repos.hubs[ACME].push("b" * 40, files_of("acme"))

    r = deliver(repos, "push", "Acme/Knowledge", HOOK_SECRETS[ACME], ref="refs/heads/master")
    assert (r.status_code, r.text) == (202, "Sync queued")
    time.sleep(0.3)
    assert live_commit(repos, ACME) == "a" * 40

    set_status("active")
    deliver(repos, "push", "Acme/Knowledge", HOOK_SECRETS[ACME], ref="refs/heads/master")
    assert wait_for(lambda: live_commit(repos, ACME) == "b" * 40)


def test_a_delivery_counts_only_when_its_own_workspaces_secret_signed_it(repos):
    for id in SLUGS:
        assert live_commit(repos, id) == "a" * 40
    repos.hubs[ZEN].push("b" * 40, files_of("zen"))
    master = "refs/heads/master"

    crossed = deliver(repos, "push", "zen/knowledge", HOOK_SECRETS[ACME], ref=master)
    unsigned = deliver(repos, "push", "zen/knowledge", "n" * 40, ref=master)
    branch = deliver(repos, "push", "zen/knowledge", HOOK_SECRETS[ZEN], ref="refs/heads/x")

    assert (crossed.status_code, crossed.text) == (202, "Ignored: another repo")
    assert unsigned.status_code == 401
    assert branch.text == "Ignored: another branch"
    time.sleep(0.3)
    assert live_commit(repos, ZEN) == "a" * 40
    assert deliver(repos, "push", "zen/knowledge", HOOK_SECRETS[ZEN], ref=master).status_code == 202
    assert wait_for(lambda: live_commit(repos, ZEN) == "b" * 40)


def test_a_repo_is_one_workspaces_only(repos):
    with pytest.raises(InvalidSettings, match="already another workspace's"):
        save_settings(repos, ZEN, knowledge_repo="ACME/knowledge")
    with pytest.raises(InvalidSettings, match="already another workspace's"):
        save_settings(repos, 1, knowledge_repo="acme/knowledge", knowledge_github_token="github_x")
    # Given up by the one, it is free for the other.
    save_settings(repos, ACME, knowledge_repo=None, knowledge_github_token=None)
    save_settings(
        repos, ZEN, knowledge_repo="acme/knowledge", knowledge_github_token="github_pat_acme"
    )
    assert offerings(repos, ZEN) == ["acme0", "acme1"]


def test_leaving_a_repo_leaves_its_draft_and_pull_request(repos):
    for id in SLUGS:
        assert edit(repos, id).status_code == 200
        assert call(repos, id, "post", "/knowledge/draft/publish").status_code == 201

    save_settings(repos, ACME, knowledge_repo=None, knowledge_github_token=None)

    # The folder, filled from the repo, is its own now.
    assert offerings(repos, ACME) == ["acme0", "acme1"]
    with repos.factory() as session:
        assert session.scalars(select(KnowledgeDraft.workspace_id)).all() == [ZEN]
        states = {p.workspace_id: p.state for p in session.scalars(select(KnowledgePull))}
    assert states[ACME] != "open" and states[ZEN] == "open"


@pytest.mark.parametrize("change", [("knowledge_path", "other"), ("knowledge_branch", "main")])
def test_another_folder_or_base_branch_of_the_repo_leaves_the_draft_too(repos, change):
    """The base commit can be the same, so nothing else would tell the draft is the old one's."""
    hub = repos.hubs[ACME]
    hub.refs["main"] = hub.head
    for id in SLUGS:
        assert edit(repos, id).status_code == 200
        assert call(repos, id, "post", "/knowledge/draft/publish").status_code == 201

    save_settings(repos, ACME, **dict([change]))

    with repos.factory() as session:
        assert session.scalars(select(KnowledgeDraft.workspace_id)).all() == [ZEN]
        states = {p.workspace_id: p.state for p in session.scalars(select(KnowledgePull))}
    assert states == {ACME: "closed", ZEN: "open"}


def test_a_new_draft_waits_for_the_pull_request_left_open_on_its_branch(repos):
    hub = repos.hubs[ACME]
    hub.refs["main"] = hub.head
    assert edit(repos, ACME).status_code == 200
    assert call(repos, ACME, "post", "/knowledge/draft/publish").status_code == 201
    left = hub.refs["wingman/draft"]
    save_settings(repos, ACME, knowledge_branch="main")

    refused = edit(repos, ACME)
    assert refused.status_code >= 400 and "#101" in refused.text
    assert hub.refs["wingman/draft"] == left

    hub.close(101)
    assert edit(repos, ACME).status_code == 200
    assert hub.parents[hub.refs["wingman/draft"]] == hub.refs["main"]


def test_settings_that_keep_the_source_keep_the_draft(repos):
    assert edit(repos, ACME).status_code == 200
    save_settings(
        repos,
        ACME,
        knowledge_path="knowledge",
        knowledge_branch="master",
        knowledge_pr_labels="wording",
    )
    repos.deps.holders.get(ACME)
    # GitHub ignores the case of a repo's name.
    save_settings(repos, ACME, knowledge_repo=repos.hubs[ACME].repo.upper())
    with repos.factory() as session:
        assert session.scalars(select(KnowledgeDraft.workspace_id)).all() == [ACME]


def test_a_store_kept_past_a_change_of_repo_leaves_the_new_repos_draft_alone(repos):
    """A request that got its holder before the change and runs after it."""
    assert edit(repos, ACME).status_code == 200
    stale = repos.deps.holders.get(ACME).drafts
    old_hub = repos.hubs[ACME]
    save_settings(repos, ZEN, knowledge_repo=None, knowledge_github_token=None)
    save_settings(
        repos, ACME, knowledge_repo="zen/knowledge", knowledge_github_token="github_pat_zen"
    )
    assert edit(repos, ACME).status_code == 200
    assert call(repos, ACME, "post", "/knowledge/draft/publish").status_code == 201
    # The old repo has a PR of the same number, closed, and still the old draft's branch.
    old_hub.pulls[101] = {"head": "wingman/draft", "base": "master", "state": "closed"}
    writes = list(old_hub.writes)

    stale.follow()
    assert stale.publish().code == "retired"
    assert stale.discard().code == "retired"

    assert old_hub.writes == writes
    with repos.factory() as session:
        assert session.scalars(select(KnowledgeDraft.workspace_id)).all() == [ACME]
        [pull] = session.scalars(select(KnowledgePull)).all()
        assert (pull.number, pull.state) == (101, "open")


# ---------------------------------------------------------------- while it changes


def test_a_build_overtaken_by_a_change_of_settings_is_not_kept(folders, monkeypatch):
    building, go = threading.Event(), threading.Event()
    seen = []

    def slow(**kwargs):
        seen.append(kwargs["token"])
        if len(seen) == 1:
            building.set()
            assert go.wait(10)
        return OfferingsApi(**kwargs)

    monkeypatch.setattr(web_app, "OfferingsApi", slow)
    save_settings(folders, ACME, offerings_api_token="first")
    got = []
    threads = [
        threading.Thread(target=lambda: got.append(folders.deps.holders.get(ACME)))
        for _ in range(2)
    ]
    threads[0].start()
    assert building.wait(10)
    save_settings(folders, ACME, offerings_api_token="second")
    threads[1].start()
    go.set()
    for thread in threads:
        thread.join(10)

    assert seen == ["first", "second"]
    assert len(got) == 2 and got[0] is got[1] is folders.deps.holders.get(ACME)


# ---------------------------------------------------------------- the default workspace


@pytest.fixture
def served(tmp_path):
    """The default workspace as `wingman serve` builds it, on a folder of its own."""
    shutil.copytree(EVENTCO, tmp_path / "knowledge")
    url = f"sqlite:///{tmp_path / 'wingman.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    settings = Settings(
        dashboard_password="x",
        session_secret="x",
        database_url=url,
        knowledge_dir=tmp_path / "knowledge",
        offerings_saved_copy=tmp_path / "offerings.json",
        drafter="fake",
        wingman_secrets_key=Fernet.generate_key().decode(),
        _env_file=None,
    )
    deps = build_deps(settings)
    create_app(deps, start_worker=False)
    return deps


def change_default(deps, **changes):
    with deps.session_factory() as session:
        deps.workspace_settings.save(session, 1, changes, who=Who(), now=utcnow())


def test_the_default_workspaces_new_folder_is_used_without_a_restart(served, tmp_path):
    old = served.holder
    assert served.holders.get(1) is old and old.folder == tmp_path / "knowledge"
    write_folder(tmp_path / "other", "other")

    change_default(served, knowledge_dir=str(tmp_path / "other"))

    assert served.holder is not old and served.holders.get(1) is served.holder
    assert {o.id for o in served.holder.current.offerings} == {"other0", "other1"}
    with served.session_factory() as session:
        kept = session.scalars(select(KnowledgeVersion.version).order_by(KnowledgeVersion.id))
        assert kept.all() == [old.current.version, served.holder.current.version]


def test_the_default_workspace_keeps_its_knowledge_when_the_new_doesnt_load(served, tmp_path):
    old = served.holder

    change_default(served, knowledge_dir=str(tmp_path / "nothing-here"))

    assert served.holder is old
    text, opened = old.read_file("faqs.yaml")
    assert old.save("faqs.yaml", text.replace(OLD.encode(), NEW.encode()), opened).ok
