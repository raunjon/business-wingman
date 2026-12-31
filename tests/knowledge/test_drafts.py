"""The draft store (BW-113) under concurrency: saves run one at a time, a stale one is refused,
and a sync that lands during a save rebases the draft once the save has been recorded."""

import shutil
import threading
import time
from pathlib import Path

import pytest
from sqlalchemy import select

from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.db.models import KnowledgeDraft
from wingman_leads.knowledge.drafts import DraftStore
from wingman_leads.knowledge.github import Author
from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED, KnowledgeHolder, KnowledgeRepo
from wingman_leads.knowledge.loader import FILES, file_version
from wingman_leads.knowledge.versions import VersionLog

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "eventco"
BRANCH = "wingman/draft"


def example_files() -> dict[str, bytes]:
    return {n: (EXAMPLES / n).read_bytes() for n in FILES if (EXAMPLES / n).exists()}


class FakeGit:
    """A repo in memory: the reader and the writer the holder and the store use."""

    repo = "acme/knowledge"

    def __init__(self, files: dict[str, bytes]):
        self.commits: dict[str, dict[str, bytes]] = {"c1": dict(files)}
        self.parents: dict[str, str | None] = {"c1": None}
        self.refs = {"master": "c1"}
        self.n = 1
        self.slow = 0.0
        self.on_commit = None
        self.lock = threading.Lock()

    def push(self, sha: str, files: dict[str, bytes]) -> None:
        self.commits[sha] = dict(files)
        self.parents[sha] = self.refs["master"]
        self.refs["master"] = sha

    def head(self, branch: str) -> str:
        return self.refs[branch]

    def files_at(self, commit, folder, names) -> dict[str, bytes]:
        return dict(self.commits[commit])

    def commit_files(self, parent, folder, changes, message, author) -> str:
        if self.on_commit is not None:
            hook, self.on_commit = self.on_commit, None
            hook()
        time.sleep(self.slow)
        files = dict(self.commits[parent])
        for name, content in changes.items():
            if content is None:
                files.pop(name, None)
            else:
                files[name] = content
        with self.lock:
            self.n += 1
            sha = f"d{self.n}"
        self.commits[sha] = files
        self.parents[sha] = parent
        return sha

    def find_pull(self, head, state="all") -> None:
        """No pull requests in this repo."""
        return None

    def set_branch(self, branch, commit) -> None:
        self.refs[branch] = commit

    def delete_branch(self, branch) -> None:
        self.refs.pop(branch, None)


@pytest.fixture
def sessions(tmp_path: Path):
    engine = make_engine(f"sqlite:///{tmp_path / 'wingman.db'}")
    Base.metadata.create_all(engine)
    yield make_session_factory(engine, events=True)
    engine.dispose()


@pytest.fixture
def git():
    return FakeGit(example_files())


@pytest.fixture
def holder(tmp_path, git, sessions):
    folder = tmp_path / "knowledge"
    shutil.copytree(EXAMPLES, folder)
    h = KnowledgeHolder(folder, repo=KnowledgeRepo(git))
    h.keep_versions(VersionLog(sessions))
    h.keep_drafts(
        DraftStore(h, sessions, git, branch=BRANCH, folder="knowledge", author=Author("W", "w@x"))
    )
    return h


def row(sessions) -> KnowledgeDraft | None:
    with sessions() as s:
        return s.scalars(select(KnowledgeDraft)).first()


def run_together(*calls):
    results = [None] * len(calls)
    start = threading.Barrier(len(calls))

    def go(i, call):
        start.wait()
        results[i] = call()

    threads = [threading.Thread(target=go, args=(i, c)) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return results


def test_two_saves_of_different_files_both_land_one_after_the_other(holder, git, sessions):
    faqs = example_files()["faqs.yaml"] + b"\n"
    policies = example_files()["policies.md"] + b"\n"
    git.slow = 0.2

    a, b = run_together(
        lambda: holder.edit("faqs.yaml", faqs, file_version(example_files()["faqs.yaml"])),
        lambda: holder.edit("policies.md", policies, file_version(example_files()["policies.md"])),
    )

    assert a.ok and b.ok
    head = git.refs[BRANCH]
    assert git.commits[head]["faqs.yaml"] == faqs
    assert git.commits[head]["policies.md"] == policies
    # One after the other: the second commit is built on the first, which is built on live.
    assert git.parents[git.parents[head]] == "c1"
    assert row(sessions).head_commit == head
    assert row(sessions).changed == ["faqs.yaml", "policies.md"]


def test_two_saves_of_the_same_revision_one_is_refused(holder, git, sessions):
    opened = file_version(example_files()["faqs.yaml"])
    git.slow = 0.2

    a, b = run_together(
        lambda: holder.edit("faqs.yaml", example_files()["faqs.yaml"] + b"\n", opened),
        lambda: holder.edit("faqs.yaml", example_files()["faqs.yaml"] + b"\n\n", opened),
    )

    assert sorted([a.ok, b.ok]) == [False, True]
    refused = a if not a.ok else b
    assert refused.errors == [CHANGED_SINCE_OPENED]
    assert git.parents[git.refs[BRANCH]] == "c1"  # only one commit made it


def test_a_sync_during_a_save_rebases_after_the_save_is_recorded(holder, git, sessions):
    faqs = example_files()["faqs.yaml"] + b"\n"
    policies = example_files()["policies.md"] + b"\n"
    syncs = []

    def new_base_arrives():
        git.push("c2", {**example_files(), "policies.md": policies})
        t = threading.Thread(target=lambda: syncs.append(holder.sync()))
        t.start()
        syncs.append(t)

    git.on_commit = new_base_arrives
    git.slow = 0.2

    result = holder.edit("faqs.yaml", faqs, file_version(example_files()["faqs.yaml"]))
    syncs[0].join(10)

    assert result.ok
    assert holder.live_commit == "c2"
    stored = row(sessions)
    assert stored.base_commit == "c2" and stored.state == "open"
    head = git.refs[BRANCH]
    assert git.parents[head] == "c2"
    assert git.commits[head]["faqs.yaml"] == faqs
    assert git.commits[head]["policies.md"] == policies


# -- review findings (PR #110) -------------------------------------------------------------------


def faqs_v(content: bytes) -> str:
    return file_version(content)


def test_a_save_after_the_base_moved_but_before_reconcile_still_finds_the_conflict(
    holder, git, sessions
):
    """A save that gets the draft lock between a sync going live and its reconcile must not
    rebuild a file changed on both sides onto the new base as if nothing conflicted."""
    original = example_files()["faqs.yaml"]
    mine = original.replace(b"limited street parking", b"Paid parking", 1)
    assert holder.edit("faqs.yaml", mine, faqs_v(original)).ok
    theirs = original.replace(b"limited street parking", b"valet", 1)
    git.push("c2", {**example_files(), "faqs.yaml": theirs})
    store = holder.drafts
    holder._drafts = None  # the sync goes live without reconciling, as if it hadn't got there
    holder.sync()
    holder._drafts = store

    policies = example_files()["policies.md"] + b"\n"
    assert holder.edit("policies.md", policies, faqs_v(example_files()["policies.md"])).ok

    stored = row(sessions)
    assert stored.state == "conflict" and stored.conflicts == ["faqs.yaml"]
    assert git.commits[git.refs[BRANCH]]["faqs.yaml"] == mine  # nothing rebuilt over theirs
    holder.drafts.reconcile()
    assert row(sessions).conflicts == ["faqs.yaml"]


def test_a_file_saved_back_to_live_leaves_the_draft(holder, git, sessions):
    original = example_files()["faqs.yaml"]
    mine = original + b"\n"
    holder.edit("faqs.yaml", mine, faqs_v(original))
    policies = example_files()["policies.md"] + b"\n"
    holder.edit("policies.md", policies, faqs_v(example_files()["policies.md"]))

    assert holder.edit("faqs.yaml", original, faqs_v(mine)).ok

    stored = row(sessions)
    assert "faqs.yaml" not in stored.files and "faqs.yaml" not in stored.bases
    assert stored.changed == ["policies.md"]
    # A later live change to faqs.yaml is no conflict and shows in the editor.
    theirs = original + b"\n\n"
    git.push("c2", {**example_files(), "faqs.yaml": theirs})
    holder.sync()
    assert row(sessions).state == "open"
    assert holder.read_for_edit("faqs.yaml")[0] == theirs


def test_saving_every_file_back_to_live_removes_the_draft(holder, git, sessions):
    original = example_files()["faqs.yaml"]
    holder.edit("faqs.yaml", original + b"\n", faqs_v(original))

    assert holder.edit("faqs.yaml", original, faqs_v(original + b"\n")).ok

    assert row(sessions) is None and BRANCH not in git.refs


def test_a_matched_file_is_dropped_even_while_another_stays_conflicted(holder, git, sessions):
    faqs = example_files()["faqs.yaml"]
    policies = example_files()["policies.md"]
    my_faqs = faqs.replace(b"limited street parking", b"Paid parking", 1)
    my_policies = policies + b"\n"
    holder.edit("faqs.yaml", my_faqs, faqs_v(faqs))
    holder.edit("policies.md", my_policies, faqs_v(policies))
    their_faqs = faqs.replace(b"limited street parking", b"valet", 1)
    git.push("c2", {**example_files(), "faqs.yaml": their_faqs})
    holder.sync()
    assert row(sessions).conflicts == ["faqs.yaml"]

    # The base now says what the draft's policies.md does; faqs.yaml stays conflicted.
    git.push("c3", {**example_files(), "faqs.yaml": their_faqs, "policies.md": my_policies})
    holder.sync()

    stored = row(sessions)
    assert stored.conflicts == ["faqs.yaml"]
    assert "policies.md" not in stored.files and stored.changed == ["faqs.yaml"]


def test_the_drafts_own_settings_decide_where_its_offerings_come_from(tmp_path, sessions):
    """Live offerings come from an API; a restored draft with offerings.yaml and no
    offerings_url can edit them."""
    import httpx

    from wingman_leads.knowledge.offerings_api import OfferingsApi

    url = "https://shop.example.com/api/offerings"
    file_based = example_files()
    live = {k: v for k, v in file_based.items() if k != "offerings.yaml"}
    live["settings.yaml"] = file_based["settings.yaml"] + f"offerings_url: {url}\n".encode()
    body = (EXAMPLES.parent / "api" / "eventco-offerings.json").read_bytes()
    api = OfferingsApi(
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))
        ),
        saved_copy=tmp_path / "data" / "offerings.json",
    )
    git = FakeGit(live)
    folder = tmp_path / "knowledge"
    shutil.copytree(EXAMPLES, folder)
    h = KnowledgeHolder(folder, api, repo=KnowledgeRepo(git))
    h.keep_drafts(
        DraftStore(h, sessions, git, branch=BRANCH, folder="knowledge", author=Author("W", "w@x"))
    )
    assert h.offerings_url == url and h.edit_offerings_url == url

    assert h.edit_restore({n: c.decode() for n, c in file_based.items()}).ok
    assert h.edit_offerings_url is None
    content, revision, from_draft = h.read_for_edit("offerings.yaml")
    assert from_draft and content == file_based["offerings.yaml"]

    result = h.edit("offerings.yaml", content + b"\n", revision)

    assert result.ok, result.errors
    assert git.commits[git.refs[BRANCH]]["offerings.yaml"] == content + b"\n"
