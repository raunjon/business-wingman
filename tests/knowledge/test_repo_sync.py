"""Knowledge that follows a GitHub repo (BW-111): the base branch is checked and made live at
start, on Reload and by the poll; a broken one never goes live; editing is refused meanwhile."""

import shutil
import threading
import time
from pathlib import Path

import pytest
from sqlalchemy import select

from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.db.models import Event
from wingman_leads.knowledge.github import GitHubAuthError, GitHubNotFound, GitHubUnreachable
from wingman_leads.knowledge.holder import (
    KnowledgeHolder,
    KnowledgeRepo,
    SyncThread,
    from_repo_message,
)
from wingman_leads.knowledge.loader import FILES, file_version
from wingman_leads.knowledge.versions import VersionLog

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
REPO = "acme/knowledge"
REFUSED = from_repo_message(REPO)


def example_files() -> dict[str, bytes]:
    folder = EXAMPLES / "eventco"
    return {n: (folder / n).read_bytes() for n in FILES if (folder / n).exists()}


def edited(files: dict[str, bytes], name: str, old: bytes, new: bytes) -> dict[str, bytes]:
    assert old in files[name]
    return {**files, name: files[name].replace(old, new, 1)}


class FakeRepo:
    """A repo whose base branch moves when the test pushes a commit."""

    repo = REPO

    def __init__(self, files: dict[str, bytes]):
        self.commits = {"c1": dict(files)}
        self.current = "c1"
        self.fetched: list[str] = []
        self.fail: Exception | None = None
        self.on_fetch = None

    def push(self, commit: str, files: dict[str, bytes]) -> None:
        self.commits[commit] = dict(files)
        self.current = commit

    def head(self, branch: str) -> str:
        assert branch == "master"
        if self.fail is not None:
            raise self.fail
        return self.current

    def files_at(self, commit: str, folder: str, names) -> dict[str, bytes]:
        assert folder == "knowledge"
        self.fetched.append(commit)
        if self.on_fetch is not None:
            self.on_fetch()
        return dict(self.commits[commit])


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EXAMPLES / "eventco", copy)
    return copy


@pytest.fixture
def sessions(tmp_path: Path):
    engine = make_engine(f"sqlite:///{tmp_path / 'wingman.db'}")
    Base.metadata.create_all(engine)
    yield make_session_factory(engine, events=True)
    engine.dispose()


def holder_for(folder: Path, repo: FakeRepo, sessions=None) -> KnowledgeHolder:
    holder = KnowledgeHolder(folder, repo=KnowledgeRepo(repo))
    if sessions is not None:
        holder.keep_versions(VersionLog(sessions))
    return holder


def on_disk(folder: Path) -> dict[str, bytes]:
    return {n: (folder / n).read_bytes() for n in FILES if (folder / n).exists()}


def events(sessions) -> list[tuple[str, dict]]:
    with sessions() as s:
        return [(e.type, e.payload["data"]) for e in s.scalars(select(Event).order_by(Event.id))]


# -- start ---------------------------------------------------------------------------------------


def test_start_writes_the_base_branch_to_the_folder_and_keeps_it_as_a_sync(folder, sessions):
    files = edited(example_files(), "faqs.yaml", b"limited street parking", b"Paid parking")
    repo = FakeRepo(files)

    holder = holder_for(folder, repo, sessions)

    assert "Paid parking" in holder.current.entry("faq:parking").answer
    assert on_disk(folder) == files
    assert holder.live_commit == "c1"
    status = holder.repo_status
    assert (status.repo, status.branch, status.live_commit, status.problems) == (
        REPO,
        "master",
        "c1",
        [],
    )
    assert status.synced_at is not None
    [kept] = VersionLog(sessions).recent()
    assert (kept.how, kept.commit, kept.version) == ("sync", "c1", holder.current.version)
    assert events(sessions) == [
        ("knowledge.synced", {"version": holder.current.version, "commit": "c1"})
    ]


def test_a_file_the_commit_lacks_is_removed_from_the_folder(folder):
    files = example_files()
    assert "rules.yaml" in files
    del files["rules.yaml"]

    holder_for(folder, FakeRepo(files))

    assert not (folder / "rules.yaml").exists()


@pytest.mark.parametrize(
    "failure",
    [
        GitHubAuthError("GitHub: the token was refused (HTTP 401)"),
        GitHubNotFound("GitHub: acme/knowledge was not found (HTTP 404)"),
        GitHubUnreachable("GitHub: no answer within 10 seconds"),
    ],
)
def test_github_failing_at_start_starts_on_the_folder_and_says_so(folder, sessions, failure):
    before = on_disk(folder)
    repo = FakeRepo(example_files())
    repo.fail = failure

    holder = holder_for(folder, repo, sessions)

    assert on_disk(folder) == before
    assert holder.live_commit is None
    assert holder.repo_status.problems == [str(failure)]
    assert holder.repo_status.synced_at is None
    [kept] = VersionLog(sessions).recent()
    assert (kept.how, kept.commit) == ("start", None)


def test_a_broken_base_branch_at_start_starts_on_the_folder(folder):
    before = on_disk(folder)
    broken = edited(example_files(), "offerings.yaml", b"price: 1500", b"price: lots")

    holder = holder_for(folder, FakeRepo(broken))

    assert on_disk(folder) == before
    assert holder.live_commit is None
    assert any("offerings.yaml" in p and "price" in p for p in holder.repo_status.problems)


# -- sync ----------------------------------------------------------------------------------------


def test_a_new_commit_goes_live_kept_with_its_sha_and_announced(folder, sessions):
    repo = FakeRepo(example_files())
    holder = holder_for(folder, repo, sessions)
    first = holder.current.version
    files = edited(example_files(), "faqs.yaml", b"limited street parking", b"Paid parking")
    repo.push("c2", files)

    result = holder.sync()

    assert result.ok and result.version == holder.current.version != first
    assert "Paid parking" in holder.current.entry("faq:parking").answer
    assert on_disk(folder) == files
    assert holder.live_commit == "c2" == holder.repo_status.live_commit
    newest = VersionLog(sessions).recent()[0]
    assert (newest.how, newest.commit, newest.changed) == ("sync", "c2", ["faqs.yaml"])
    assert events(sessions)[-2:] == [
        ("knowledge.changed", {"version": result.version, "files": ["faqs.yaml"], "how": "sync"}),
        ("knowledge.synced", {"version": result.version, "commit": "c2"}),
    ]


def test_a_new_commit_with_the_same_files_is_kept_but_changes_nothing(folder, sessions):
    repo = FakeRepo(example_files())
    holder = holder_for(folder, repo, sessions)
    repo.push("c2", example_files())

    assert holder.sync().ok
    newest = VersionLog(sessions).recent()[0]
    assert (newest.commit, newest.changed) == ("c2", [])
    assert [t for t, _ in events(sessions)] == ["knowledge.synced", "knowledge.synced"]


def test_an_unchanged_head_fetches_nothing(folder, sessions):
    repo = FakeRepo(example_files())
    holder = holder_for(folder, repo, sessions)
    assert repo.fetched == ["c1"]

    result = holder.sync()

    assert result.ok
    assert repo.fetched == ["c1"]
    assert len(VersionLog(sessions).recent()) == 1


def test_a_broken_commit_leaves_the_live_version_and_files_alone(folder, sessions):
    repo = FakeRepo(example_files())
    holder = holder_for(folder, repo, sessions)
    live, before = holder.current, on_disk(folder)
    repo.push("c2", edited(example_files(), "offerings.yaml", b"price: 1500", b"price: lots"))

    result = holder.sync()

    assert result.ok is False
    assert any("offerings.yaml" in e and "price" in e for e in result.errors)
    assert holder.current is live and holder.live_commit == "c1"
    assert on_disk(folder) == before
    assert holder.repo_status.problems == result.errors
    assert len(VersionLog(sessions).recent()) == 1
    # Fixed on the branch: the next sync makes it live and clears the problem.
    repo.push("c3", example_files())
    assert holder.sync().ok
    assert holder.live_commit == "c3" and holder.repo_status.problems == []


@pytest.mark.parametrize(
    "failure",
    [GitHubAuthError("GitHub: refused"), GitHubNotFound("GitHub: gone"), GitHubUnreachable("x")],
)
def test_github_failing_during_a_poll_changes_nothing(folder, sessions, failure):
    repo = FakeRepo(example_files())
    holder = holder_for(folder, repo, sessions)
    live, before, synced = holder.current, on_disk(folder), holder.repo_status.synced_at
    repo.push("c2", edited(example_files(), "faqs.yaml", b"limited street parking", b"Paid"))
    repo.fail = failure

    result = holder.sync()

    assert (result.ok, result.code, result.errors) == (False, "github", [str(failure)])
    assert holder.current is live and on_disk(folder) == before
    assert holder.repo_status.problems == [str(failure)]
    assert holder.repo_status.synced_at == synced
    assert len(VersionLog(sessions).recent()) == 1


def test_reload_syncs_in_repo_mode(folder):
    repo = FakeRepo(example_files())
    holder = holder_for(folder, repo)
    files = edited(example_files(), "faqs.yaml", b"limited street parking", b"Paid parking")
    repo.push("c2", files)

    assert holder.reload().ok
    assert holder.live_commit == "c2" and on_disk(folder) == files


def test_a_hand_edit_in_the_folder_is_replaced_by_the_next_commit(folder):
    repo = FakeRepo(example_files())
    holder = holder_for(folder, repo)
    (folder / "business.md").write_bytes(b"edited by hand")
    repo.push("c2", edited(example_files(), "faqs.yaml", b"limited street parking", b"Paid"))

    assert holder.sync().ok
    assert on_disk(folder) == repo.commits["c2"]


def test_the_poll_thread_syncs(folder):
    repo = FakeRepo(example_files())
    holder = holder_for(folder, repo)
    repo.push("c2", edited(example_files(), "faqs.yaml", b"limited street parking", b"Paid"))
    thread = SyncThread(holder, 0.01)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while holder.live_commit != "c2" and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        thread.stop()
    assert holder.live_commit == "c2"


# -- editing in repo mode ------------------------------------------------------------------------


def test_saves_and_restores_are_refused_in_repo_mode(folder, sessions):
    holder = holder_for(folder, FakeRepo(example_files()), sessions)
    before = on_disk(folder)
    content = (folder / "faqs.yaml").read_bytes()

    saved = holder.save("faqs.yaml", content + b"\n", file_version(content))
    restored = holder.restore({n: c.decode() for n, c in example_files().items()})

    for result in (saved, restored):
        assert (result.ok, result.code, result.errors) == (False, "from_repo", [REFUSED])
    assert on_disk(folder) == before


def test_a_save_during_a_sync_is_refused_at_once_and_the_sync_lands(folder, sessions):
    """GitHub is read outside the holder's lock: a save attempted while a sync is fetching is
    refused without waiting, writes nothing, and the sync then goes live."""
    repo = FakeRepo(example_files())
    holder = holder_for(folder, repo, sessions)
    files = edited(example_files(), "faqs.yaml", b"limited street parking", b"Paid parking")
    repo.push("c2", files)
    fetching, release = threading.Event(), threading.Event()

    def slow_fetch():
        fetching.set()
        assert release.wait(5)

    repo.on_fetch = slow_fetch
    results = {}
    syncing = threading.Thread(target=lambda: results.setdefault("sync", holder.sync()))
    syncing.start()
    assert fetching.wait(5)

    content = (folder / "faqs.yaml").read_bytes()
    started = time.monotonic()
    saved = holder.save("faqs.yaml", content.replace(b"parking", b"PARKING"), "x")
    assert time.monotonic() - started < 1
    assert (saved.ok, saved.code) == (False, "from_repo")
    # The holder's lock is free while GitHub is being read.
    assert holder._lock.acquire(timeout=1)
    holder._lock.release()

    release.set()
    syncing.join(5)
    assert results["sync"].ok
    assert on_disk(folder) == files
    assert holder.live_commit == "c2"


def test_two_syncs_at_once_never_put_an_older_commit_back(folder):
    repo = FakeRepo(example_files())
    holder = holder_for(folder, repo)
    old = edited(example_files(), "faqs.yaml", b"limited street parking", b"Old")
    new = edited(example_files(), "faqs.yaml", b"limited street parking", b"New")
    repo.push("c2", old)
    fetching, release = threading.Event(), threading.Event()

    def slow_once():
        repo.on_fetch = None
        fetching.set()
        assert release.wait(5)

    repo.on_fetch = slow_once
    first = threading.Thread(target=holder.sync)
    first.start()
    assert fetching.wait(5)
    repo.push("c3", new)
    second = threading.Thread(target=holder.sync)
    second.start()
    release.set()
    first.join(5)
    second.join(5)

    assert holder.live_commit == "c3"
    assert on_disk(folder) == new


# -- no repo -------------------------------------------------------------------------------------


def test_without_a_repo_nothing_changes(folder):
    holder = KnowledgeHolder(folder)
    assert holder.repo is None and holder.repo_status is None and holder.live_commit is None
    content = (folder / "faqs.yaml").read_bytes()
    edit = content.replace(b"limited street parking", b"Paid parking", 1)
    assert holder.save("faqs.yaml", edit, file_version(content)).ok
    assert holder.reload().ok
    with pytest.raises(RuntimeError):
        holder.sync()


def test_a_new_commit_with_the_same_files_but_new_offerings_is_announced(folder, sessions):
    """Codex on #108: with offerings_url, a commit with unchanged files can still make a new
    version live (the fetched offerings changed); `knowledge.changed` must say so."""
    import httpx

    from wingman_leads.knowledge.offerings_api import OfferingsApi

    url = "https://shop.example.com/api/offerings"
    files = example_files()
    del files["offerings.yaml"]
    files["settings.yaml"] += f"offerings_url: {url}\n".encode()
    body = {"now": (EXAMPLES / "api" / "eventco-offerings.json").read_bytes()}
    api = OfferingsApi(
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body["now"]))
        )
    )
    repo = FakeRepo(files)
    holder = KnowledgeHolder(folder, api, repo=KnowledgeRepo(repo))
    holder.keep_versions(VersionLog(sessions))
    first = holder.current.version
    body["now"] = body["now"].replace(b"1500", b"1750", 1)
    assert body["now"] != (EXAMPLES / "api" / "eventco-offerings.json").read_bytes()
    repo.push("c2", files)

    result = holder.sync()

    assert result.ok and result.version != first
    assert events(sessions)[-2:] == [
        ("knowledge.changed", {"version": result.version, "files": [], "how": "sync"}),
        ("knowledge.synced", {"version": result.version, "commit": "c2"}),
    ]


def test_a_woken_thread_syncs_soon_and_stops_promptly(folder):
    """BW-112: `wake()` syncs without waiting for the poll; `stop()` doesn't wait out a settle."""
    repo = FakeRepo(example_files())
    holder = holder_for(folder, repo)
    repo.push("c2", edited(example_files(), "faqs.yaml", b"limited street parking", b"Paid"))
    thread = SyncThread(holder, interval=3600, settle=0.05)
    thread.start()
    try:
        thread.wake()
        deadline = time.monotonic() + 5
        while holder.live_commit != "c2" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert holder.live_commit == "c2"
    finally:
        started = time.monotonic()
        thread.stop()
    assert not thread.is_alive() and time.monotonic() - started < 2
