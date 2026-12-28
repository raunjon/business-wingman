"""GitHub's webhook for the knowledge repo (BW-112): a signed push to the base branch wakes the
sync, which reads GitHub's API (never the body); everything else is acknowledged and ignored."""

import hashlib
import hmac
import json
import shutil
import threading
import time
from pathlib import Path

import pytest
from world import EVENTCO, World

from wingman_leads.knowledge.holder import KnowledgeHolder, KnowledgeRepo, SyncThread
from wingman_leads.knowledge.loader import FILES

SECRET = "github-webhook-secret-0123456789abcdef"
REPO = "acme/knowledge"
REPO_SETTINGS = {
    "knowledge_repo": REPO,
    "knowledge_github_token": "github_pat_test",
    "knowledge_webhook_secret": SECRET,
}


class FakeRepo:
    repo = REPO

    def __init__(self):
        files = {n: (EVENTCO / n).read_bytes() for n in FILES if (EVENTCO / n).exists()}
        self.commits = {"c1": files}
        self.current = "c1"
        self.heads = 0
        self.fetched: list[str] = []
        self.slow: threading.Event | None = None

    def push(self, commit, files):
        self.commits[commit] = files
        self.current = commit

    def head(self, branch):
        self.heads += 1
        return self.current

    def files_at(self, commit, folder, names):
        self.fetched.append(commit)
        if self.slow is not None:
            assert self.slow.wait(5)
        return dict(self.commits[commit])


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, copy)
    return copy


@pytest.fixture
def repo():
    return FakeRepo()


def make_world(tmp_path, folder, repo, settings=REPO_SETTINGS) -> World:
    holder = KnowledgeHolder(folder, repo=KnowledgeRepo(repo))
    return World(tmp_path, holder=holder, settings=settings)


@pytest.fixture
def world(tmp_path, folder, repo):
    w = make_world(tmp_path, folder, repo)
    yield w
    w.engine.dispose()


@pytest.fixture
def syncer(world):
    """The app's sync thread, running with a long poll so only wakes sync."""
    thread = SyncThread(world.holder, interval=3600, settle=0.2)
    world.client.app.state.knowledge_syncer = thread
    thread.start()
    yield thread
    thread.stop()


def deliver(world, event, payload, secret=SECRET, signature=None):
    body = json.dumps(payload).encode()
    if signature is None:
        signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": event, "Content-Type": "application/json"}
    if signature != "":
        headers["X-Hub-Signature-256"] = signature
    return world.client.post("/webhooks/github", content=body, headers=headers)


def push(ref="refs/heads/master", repo=REPO, **extra):
    return {"ref": ref, "repository": {"full_name": repo}, **extra}


def faq_edit():
    files = {n: (EVENTCO / n).read_bytes() for n in FILES if (EVENTCO / n).exists()}
    files["faqs.yaml"] = files["faqs.yaml"].replace(b"limited street parking", b"Paid", 1)
    return files


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    return condition()


def test_a_signed_push_to_the_base_branch_syncs(world, repo, syncer, folder):
    repo.push("c2", faq_edit())

    r = deliver(world, "push", push())

    assert r.status_code == 202
    assert wait_for(lambda: world.holder.live_commit == "c2")
    assert b"Paid" in (folder / "faqs.yaml").read_bytes()
    assert repo.fetched == ["c1", "c2"]


@pytest.mark.parametrize(
    ("signature", "secret"),
    [("", SECRET), ("sha256=" + "0" * 64, SECRET), (None, "another-secret-0123456789abcdef")],
    ids=["missing", "garbage", "wrong secret"],
)
def test_an_unsigned_or_wrongly_signed_push_does_nothing(world, repo, syncer, signature, secret):
    repo.push("c2", faq_edit())
    heads = repo.heads

    r = deliver(world, "push", push(), secret=secret, signature=signature)

    assert r.status_code == 401
    time.sleep(0.5)
    assert repo.heads == heads and world.holder.live_commit == "c1"
    assert world.client.app.state.github_delivery is None


@pytest.mark.parametrize(
    "payload",
    [push(ref="refs/heads/feature"), push(ref="refs/tags/v1"), push(repo="acme/other")],
    ids=["another branch", "a tag", "another repo"],
)
def test_other_branches_and_repos_are_ignored(world, repo, syncer, payload):
    repo.push("c2", faq_edit())
    heads = repo.heads

    r = deliver(world, "push", payload)

    assert r.status_code == 202
    time.sleep(0.5)
    assert repo.heads == heads and world.holder.live_commit == "c1"


def test_five_pushes_in_a_row_run_one_sync_after_the_last(world, repo, syncer):
    heads = repo.heads
    for n in range(2, 7):
        repo.push(f"c{n}", faq_edit())
        assert deliver(world, "push", push()).status_code == 202

    assert wait_for(lambda: world.holder.live_commit == "c6")
    time.sleep(0.5)
    assert repo.heads == heads + 1
    assert repo.fetched == ["c1", "c6"]


def test_the_body_s_files_are_never_used(world, repo, syncer, folder):
    """A push payload can carry anything; only GitHub's API is read."""
    payload = push(head_commit={"id": "evil"}, files={"faqs.yaml": "- id: hacked\n"})

    assert deliver(world, "push", payload).status_code == 202
    assert wait_for(lambda: repo.heads >= 2)
    time.sleep(0.2)
    assert world.holder.live_commit == "c1"
    assert b"hacked" not in (folder / "faqs.yaml").read_bytes()


def test_the_answer_does_not_wait_for_the_sync(world, repo, syncer):
    repo.push("c2", faq_edit())
    repo.slow = threading.Event()
    try:
        started = time.monotonic()
        r = deliver(world, "push", push())
        assert r.status_code == 202
        assert time.monotonic() - started < 1
        assert world.holder.live_commit == "c1"
    finally:
        repo.slow.set()
    assert wait_for(lambda: world.holder.live_commit == "c2")


def test_ping_and_other_events_are_acknowledged(world, repo, syncer):
    heads = repo.heads
    assert (
        deliver(world, "ping", {"zen": "hi", "repository": {"full_name": REPO}}).status_code == 200
    )
    assert deliver(world, "issues", {"repository": {"full_name": REPO}}).status_code == 202
    time.sleep(0.5)
    assert repo.heads == heads


def test_a_pull_request_event_wakes_the_check_of_wingman_s_prs(world, repo, syncer):
    """BW-115: a PR merged or closed on GitHub is checked soon, not at the next poll; the state
    is read from GitHub's API by the sync thread, never from the body."""
    heads = repo.heads
    pr = {"action": "closed", "pull_request": {"merged": True}, "repository": {"full_name": REPO}}
    r = deliver(world, "pull_request", pr)
    assert r.status_code == 202 and r.text == "Check queued"
    wait_for(lambda: repo.heads > heads)
    other = {**pr, "repository": {"full_name": "someone/else"}}
    assert deliver(world, "pull_request", other).text == "Ignored: another repo"


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {k: v for k, v in REPO_SETTINGS.items() if k != "knowledge_webhook_secret"},
    ],
    ids=["no repo", "no secret"],
)
def test_the_route_is_404_without_a_repo_or_a_secret(tmp_path, folder, settings):
    holder = KnowledgeHolder(folder, repo=KnowledgeRepo(FakeRepo())) if settings else None
    w = World(tmp_path, holder=holder or KnowledgeHolder(folder), settings=settings)
    try:
        assert deliver(w, "push", push()).status_code == 404
    finally:
        w.engine.dispose()


def test_the_knowledge_page_shows_how_to_set_it_up_and_the_last_delivery(world, syncer):
    world.login()
    page = world.client.get("/knowledge").text
    assert "http://localhost:8000/webhooks/github" in page
    assert "Pushes and Pull requests" in page
    assert "No signed delivery has arrived" in page
    assert SECRET not in page

    deliver(world, "ping", {"zen": "hi"})

    page = world.client.get("/knowledge").text
    assert "Last signed delivery: <code>ping</code>" in page


def test_without_a_secret_the_page_says_to_set_one(tmp_path, folder, repo):
    settings = {k: v for k, v in REPO_SETTINGS.items() if k != "knowledge_webhook_secret"}
    w = make_world(tmp_path, folder, repo, settings)
    try:
        w.login()
        assert "Set <code>KNOWLEDGE_WEBHOOK_SECRET</code>" in w.client.get("/knowledge").text
    finally:
        w.engine.dispose()
