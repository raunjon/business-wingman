"""Knowledge from a GitHub repo on the dashboard and the API (BW-111): the status shown, Reload
syncing, edits refused, and the token never shown, logged or sent."""

import base64
import logging
import shutil
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from world import EVENTCO, World

from wingman_leads.db.models import Event, KnowledgeVersion
from wingman_leads.knowledge.github import GitHubClient
from wingman_leads.knowledge.holder import KnowledgeHolder, KnowledgeRepo, from_repo_message
from wingman_leads.knowledge.loader import FILES

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
TOKEN = "github_pat_SECRET_TOKEN_0123456789abcdef"
REPO = "acme/knowledge"


class GitHub:
    """GitHub's API for one repo, whose `master` holds `files` in `knowledge/`."""

    def __init__(self, files: dict[str, bytes]):
        self.commits: dict[str, dict[str, bytes]] = {}
        self.fail_status: int | None = None
        self.push("a" * 40, files)

    def push(self, sha: str, files: dict[str, bytes]) -> None:
        self.commits[sha] = dict(files)
        self.head = sha

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if self.fail_status is not None:
            return httpx.Response(self.fail_status, json={"message": "Bad credentials"})
        path = request.url.path.removeprefix(f"/repos/{REPO}")
        if path == "/git/ref/heads/master":
            return httpx.Response(200, json={"object": {"sha": self.head}})
        if path.startswith("/git/commits/"):
            sha = path.removeprefix("/git/commits/")
            return httpx.Response(200, json={"tree": {"sha": f"root-{sha}"}})
        if path.startswith("/git/trees/root-"):
            sha = path.removeprefix("/git/trees/root-")
            return httpx.Response(
                200, json={"tree": [{"path": "knowledge", "type": "tree", "sha": f"k-{sha}"}]}
            )
        if path.startswith("/git/trees/k-"):
            sha = path.removeprefix("/git/trees/k-")
            entries = [{"path": n, "type": "blob", "sha": f"{sha}:{n}"} for n in self.commits[sha]]
            return httpx.Response(200, json={"tree": entries})
        if path.startswith("/git/blobs/"):
            sha, name = path.removeprefix("/git/blobs/").split(":")
            content = self.commits[sha][name]
            return httpx.Response(
                200, json={"encoding": "base64", "content": base64.b64encode(content).decode()}
            )
        return httpx.Response(404)


def example_files() -> dict[str, bytes]:
    return {n: (EVENTCO / n).read_bytes() for n in FILES if (EVENTCO / n).exists()}


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, copy)
    return copy


@pytest.fixture
def github():
    return GitHub(example_files())


@pytest.fixture
def world(tmp_path, folder, github, caplog):
    caplog.set_level(logging.DEBUG)
    client = GitHubClient(REPO, TOKEN, client=httpx.Client(transport=httpx.MockTransport(github)))
    holder = KnowledgeHolder(folder, repo=KnowledgeRepo(client))
    w = World(tmp_path, holder=holder, api_key=KEY, events=True)
    w.login()
    yield w
    w.engine.dispose()


def faq_edit(files: dict[str, bytes]) -> dict[str, bytes]:
    faqs = files["faqs.yaml"].replace(b"limited street parking", b"Paid parking", 1)
    return {**files, "faqs.yaml": faqs}


def test_the_knowledge_page_shows_the_repo_and_live_commit(world, github):
    page = world.client.get("/knowledge").text

    assert "From GitHub" in page
    assert REPO in page and "master" in page
    assert f"https://github.com/{REPO}/commit/{github.head}" in page
    assert github.head[:7] in page


def test_the_api_shows_the_repo_status(world, github):
    body = world.client.get("/api/knowledge", headers=AUTH).json()

    assert body["repo"]["repo"] == REPO
    assert body["repo"]["branch"] == "master"
    assert body["repo"]["path"] == "knowledge"
    assert body["repo"]["live_commit"] == github.head
    assert body["repo"]["commit_url"] == f"https://github.com/{REPO}/commit/{github.head}"
    assert body["repo"]["problems"] == []
    assert body["repo"]["synced_at"] is not None


def test_reload_on_the_settings_page_and_the_api_syncs(world, github, folder):
    github.push("b" * 40, faq_edit(example_files()))
    assert world.client.post("/settings/reload").status_code == 200
    assert world.holder.live_commit == "b" * 40
    assert b"Paid parking" in (folder / "faqs.yaml").read_bytes()

    github.push("c" * 40, example_files())
    r = world.client.post("/api/knowledge/reload", headers=AUTH)
    assert r.status_code == 200, r.text
    assert world.holder.live_commit == "c" * 40
    with world.factory() as s:
        newest = s.scalars(select(KnowledgeVersion).order_by(KnowledgeVersion.id.desc())).first()
        assert (newest.how, newest.commit) == ("sync", "c" * 40)
    versions = world.client.get("/api/knowledge/versions", headers=AUTH).json()["versions"]
    assert (versions[0]["how"], versions[0]["commit"]) == ("sync", "c" * 40)


def test_a_github_failure_on_reload_is_a_502_and_shows_on_the_page(world, github):
    github.push("b" * 40, faq_edit(example_files()))
    github.fail_status = 401
    live = world.holder.current.version

    r = world.client.post("/api/knowledge/reload", headers=AUTH)

    assert r.status_code == 502
    assert r.json()["error"]["code"] == "github_failed"
    assert world.holder.current.version == live
    assert "the token was refused" in world.client.get("/knowledge").text


def test_saves_and_restores_are_refused_with_where_to_change_it(world, folder):
    content = (folder / "faqs.yaml").read_text()
    revision = world.client.get("/api/knowledge/files/faqs.yaml", headers=AUTH).json()["revision"]

    put = world.client.put(
        "/api/knowledge/files/faqs.yaml",
        headers=AUTH,
        json={"text": content + "\n", "revision": revision},
    )
    assert put.status_code == 409
    assert put.json()["error"]["code"] == "from_repo"
    assert put.json()["error"]["message"] == from_repo_message(REPO)

    page = world.client.post(
        "/knowledge/edit",
        data={"file": "faqs.yaml", "content": content + "\n", "opened": revision},
    )
    assert from_repo_message(REPO) in page.text
    assert (folder / "faqs.yaml").read_text() == content


def test_the_token_is_never_shown_logged_or_sent(world, github, caplog):
    github.push("b" * 40, faq_edit(example_files()))
    world.client.post("/settings/reload")
    github.fail_status = 401
    world.client.post("/api/knowledge/reload", headers=AUTH)

    seen = [
        world.client.get("/knowledge").text,
        world.client.get("/settings").text,
        world.client.get("/api/knowledge", headers=AUTH).text,
        world.client.get("/api/knowledge/versions", headers=AUTH).text,
        caplog.text,
    ]
    with world.factory() as s:
        events = [e.payload for e in s.scalars(select(Event))]
    assert any(p["type"] == "knowledge.synced" for p in events)
    seen.append(str(events))
    for text in seen:
        assert TOKEN not in text
