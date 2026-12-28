"""Publishing the knowledge draft (BW-115): Publish opens one pull request from the draft branch;
Wingman follows it on GitHub; a merge goes live, clears the draft and sends
`knowledge.published`; a close keeps the draft."""

import shutil
from pathlib import Path

import httpx
import pytest
from github_fake import REPO, TOKEN, GitHub
from sqlalchemy import select
from world import EVENTCO, World

from wingman_leads.db.models import Event, KnowledgeDraft, KnowledgePull
from wingman_leads.knowledge.github import GitHubClient
from wingman_leads.knowledge.holder import KnowledgeHolder, KnowledgeRepo
from wingman_leads.knowledge.loader import FILES

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
DRAFT = "wingman/draft"
OLD, NEW = "limited street parking", "Paid parking at the venue"


def example_files() -> dict[str, bytes]:
    return {n: (EVENTCO / n).read_bytes() for n in FILES if (EVENTCO / n).exists()}


@pytest.fixture
def github():
    return GitHub(example_files())


@pytest.fixture
def world(tmp_path: Path, github):
    folder = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, folder)
    client = GitHubClient(REPO, TOKEN, client=httpx.Client(transport=httpx.MockTransport(github)))
    holder = KnowledgeHolder(folder, repo=KnowledgeRepo(client))
    w = World(
        tmp_path,
        holder=holder,
        api_key=KEY,
        events=True,
        settings={"knowledge_pr_labels": "knowledge, wingman"},
    )
    w.login()
    yield w
    w.engine.dispose()


def save(world, name="faqs.yaml", old=OLD, new=NEW):
    r = world.client.get(f"/api/knowledge/files/{name}", headers=AUTH).json()
    assert old in r["text"]
    put = world.client.put(
        f"/api/knowledge/files/{name}",
        headers=AUTH,
        json={"text": r["text"].replace(old, new, 1), "revision": r["revision"]},
    )
    assert put.status_code == 200, put.text


def publish(world, **body):
    return world.client.post("/api/knowledge/draft/publish", headers=AUTH, json=body)


def follow(world) -> None:
    world.holder.drafts.follow()


def pulls(world) -> list[KnowledgePull]:
    with world.factory() as s:
        return list(s.scalars(select(KnowledgePull).order_by(KnowledgePull.id)))


def draft(world) -> KnowledgeDraft | None:
    with world.factory() as s:
        return s.scalars(select(KnowledgeDraft)).first()


def published_events(world) -> list[dict]:
    with world.factory() as s:
        return [
            e.payload["data"]
            for e in s.scalars(select(Event).order_by(Event.id))
            if e.type == "knowledge.published"
        ]


def test_publish_opens_one_pull_request_with_title_body_and_labels(world, github):
    save(world)
    r = publish(world)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["state"] == "open" and body["number"] == 101
    assert body["url"] == f"https://github.com/{REPO}/pull/101"
    pr = github.pulls[101]
    assert (pr["head"], pr["base"], pr["title"]) == (DRAFT, "master", "Knowledge: faqs.yaml")
    assert "- `faqs.yaml`" in pr["body"] and "Checks: passed" in pr["body"]
    assert f"Version: `{draft(world).version}`" in pr["body"]
    assert "http://localhost:8000/knowledge" in pr["body"]
    assert pr["labels"] == ["knowledge", "wingman"]

    # Publishing again answers with the same PR, never a second one.
    again = publish(world, title="Another title")
    assert again.status_code == 200 and again.json()["number"] == 101
    assert len(github.pulls) == 1 and len(pulls(world)) == 1
    assert world.client.get("/api/knowledge/draft", headers=AUTH).json()["pull"]["number"] == 101


def test_the_owner_titles_the_pr_on_the_page(world, github):
    save(world)
    r = world.client.post("/knowledge/draft/publish", data={"title": "Parking is paid now"})
    assert r.status_code == 303
    assert github.pulls[101]["title"] == "Parking is paid now"
    page = world.client.get("/knowledge").text
    assert "Published as" in page and 'href="https://github.com/acme/knowledge/pull/101"' in page
    assert "Publish as a pull request" not in page


def test_publish_is_refused_with_no_draft_a_failing_draft_or_a_conflict(world, github, monkeypatch):
    from wingman_leads.knowledge.holder import KnowledgeError

    r = publish(world)
    assert r.status_code == 404 and r.json()["error"]["code"] == "no_draft"

    save(world)
    real = world.holder.check_set

    def failing(raw):
        raise KnowledgeError(["faqs.yaml: broken"])

    monkeypatch.setattr(world.holder, "check_set", failing)
    r = publish(world)
    assert r.status_code == 409 and r.json()["error"]["code"] == "draft_failing"
    assert r.json()["error"]["problems"] == ["faqs.yaml: broken"]
    monkeypatch.setattr(world.holder, "check_set", real)

    with world.factory() as s:
        row = s.scalars(select(KnowledgeDraft)).first()
        row.problems, row.state, row.conflicts = [], "conflict", ["faqs.yaml"]
        s.commit()
    r = publish(world)
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    page = world.client.post("/knowledge/draft/publish", data={})
    assert page.status_code == 409 and 'id="publish-failed"' in page.text
    assert github.pulls == {} and pulls(world) == []


def test_a_timeout_on_create_is_looked_up_by_branch_not_opened_twice(world, github):
    save(world)
    github.timeout_after_pull = True
    r = publish(world)
    assert r.status_code == 502 and r.json()["error"]["code"] == "github_unknown"
    assert [(p.state, p.number) for p in pulls(world)] == [("opening", None)]
    # Asked again before the lookup: refused, not a second PR.
    r = publish(world)
    assert r.status_code == 409 and r.json()["error"]["code"] == "pending"
    assert len(github.pulls) == 1

    follow(world)

    assert [(p.state, p.number) for p in pulls(world)] == [("open", 101)]
    assert publish(world).json()["number"] == 101
    assert len(github.pulls) == 1


def test_a_reservation_github_never_saw_is_freed(world, github):
    save(world)
    github.timeout_writes = True
    assert publish(world).json()["error"]["code"] == "github_unknown"
    github.timeout_writes = False
    assert github.pulls == {}

    follow(world)

    assert pulls(world) == []
    assert publish(world).status_code == 201 and len(github.pulls) == 1


def test_a_refused_create_frees_the_reservation(world, github):
    save(world)
    github.fail_writes = 403
    r = publish(world)
    assert r.status_code == 502 and r.json()["error"]["code"] == "github_failed"
    assert pulls(world) == []


def test_a_save_after_publishing_commits_to_the_same_branch(world, github):
    save(world)
    publish(world)
    head = github.refs[DRAFT]
    save(world, old="Paid parking", new="Paid valet parking")
    assert github.refs[DRAFT] != head
    assert github.parents[github.refs[DRAFT]] == head
    assert b"Paid valet parking" in github.branch_files(DRAFT)["faqs.yaml"]
    assert len(github.pulls) == 1


def test_a_merge_seen_by_the_poll_goes_live_and_clears_the_draft(world, github):
    save(world)
    publish(world)
    merge = github.merge(101)

    follow(world)

    assert world.holder.live_commit == merge
    assert NEW in world.client.get("/api/knowledge/files/faqs.yaml", headers=AUTH).json()["text"]
    assert draft(world) is None
    [pull] = pulls(world)
    assert (pull.state, pull.merge_commit) == ("merged", merge)
    events = published_events(world)
    assert events == [
        {
            "pr": 101,
            "url": f"https://github.com/{REPO}/pull/101",
            "kind": "draft",
            "commit": merge,
            "version": world.holder.current.version,
        }
    ]
    follow(world)  # nothing left to follow: no second event
    assert len(published_events(world)) == 1
    page = world.client.get("/knowledge").text
    assert 'id="last-published"' in page and "PR #101" in page


def test_a_merge_the_sync_sees_first_is_still_finished_by_the_follow(world, github):
    """The sync thread syncs, then follows: the sync must leave the merged draft alone."""
    save(world)
    publish(world)
    github.merge(101, delete_branch=False)

    world.holder.sync()  # the push of the merge commit
    assert draft(world) is not None  # not rebased: the follow clears it
    follow(world)

    assert draft(world) is None and len(published_events(world)) == 1


def test_edits_saved_after_the_merge_stay_as_a_new_draft(world, github):
    save(world)
    publish(world)
    merge = github.merge(101)
    save(world, old="Paid parking", new="Paid valet parking")  # before Wingman noticed

    follow(world)

    assert world.holder.live_commit == merge
    row = draft(world)
    assert row is not None and row.base_commit == merge and row.changed == ["faqs.yaml"]
    assert "Paid valet parking" in row.files["faqs.yaml"]
    assert len(published_events(world)) == 1


def test_a_close_without_merging_keeps_the_draft(world, github):
    save(world)
    publish(world)
    github.close(101)

    follow(world)

    assert [p.state for p in pulls(world)] == ["closed"]
    assert draft(world) is not None and published_events(world) == []
    page = world.client.get("/knowledge").text
    assert 'id="draft-pr-closed"' in page and "Publish as a pull request" in page
    # Published again: a new PR.
    r = publish(world)
    assert r.status_code == 201 and r.json()["number"] == 102


def test_publish_while_the_base_moved_rebases_first(world, github):
    save(world)
    files = dict(github.branch_files("master"))
    files["policies.md"] = files["policies.md"] + b"\nNew policy line.\n"
    github.push("b" * 40, files)

    r = publish(world)

    assert r.status_code == 201, r.text
    row = draft(world)
    assert row.base_commit == "b" * 40
    assert github.parents[github.refs[DRAFT]] == "b" * 40
    assert b"New policy line." in github.branch_files(DRAFT)["policies.md"]


def test_a_publish_the_sync_couldnt_rebase_is_refused(world, github):
    save(world)
    github.push("b" * 40, dict(github.branch_files("master")) | {"policies.md": b"# Policies\n"})
    github.fail_writes = 500  # the rebase commit fails
    r = publish(world)
    assert r.status_code == 502 and r.json()["error"]["code"] == "github_failed"
    assert github.pulls == {}


def test_without_a_repo_there_is_nothing_to_publish(tmp_path):
    w = World(tmp_path, api_key=KEY)
    w.login()
    try:
        r = w.client.post("/api/knowledge/draft/publish", headers=AUTH, json={})
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_from_repo"
        assert w.client.post("/knowledge/draft/publish", data={}).status_code == 404
        assert "Publish as a pull request" not in w.client.get("/knowledge").text
    finally:
        w.engine.dispose()


def test_the_page_doesnt_reload_over_a_title_being_typed(world):
    """The Knowledge page reloads on a change (a PR merged, say); a title the owner is typing
    holds the reload until the next poll."""
    import re

    script = world.client.get("/static/desk.js").text
    held = re.search(r'"htmx:beforeOnLoad", function \(event\) \{(.*?)\n  \}\);', script, re.S)
    assert held and "/knowledge/live" in held.group(1)
    assert 'getElementById("publish-title")' in held.group(1)
    assert "event.preventDefault()" in held.group(1)
    save(world)
    assert 'id="publish-title"' in world.client.get("/knowledge").text


def test_edits_saved_on_the_new_base_before_the_follow_are_kept(world, github):
    """Codex on #112: after a squash merge goes live by a sync, a save is rebuilt on the merge
    commit, which doesn't descend from the PR's head. Those edits must still stay a draft."""
    save(world)
    publish(world)
    merge = github.merge(101)  # like a squash: the merge commit's parent is the old base
    world.holder.sync()
    assert world.holder.live_commit == merge
    save(world, old="Paid parking", new="Paid valet parking")

    follow(world)

    row = draft(world)
    assert row is not None and row.base_commit == merge and row.state == "open"
    assert "Paid valet parking" in row.files["faqs.yaml"]
    assert [p.state for p in pulls(world)] == ["merged"] and len(published_events(world)) == 1


def test_a_file_saved_back_to_its_old_text_after_the_merge_is_kept(world, github):
    """Codex on #112: a reversal saved before the merge goes live matches the stale live file,
    so the draft no longer lists that file; it must still count as a post-merge edit."""
    save(world)
    save(world, name="policies.md", old="48 hours", new="72 hours")
    publish(world)
    merge = github.merge(101)
    save(world, name="policies.md", old="72 hours", new="48 hours")  # back, before the sync

    follow(world)

    assert world.holder.live_commit == merge
    row = draft(world)
    assert row is not None and row.changed == ["policies.md"]
    assert "48 hours" in row.files["policies.md"] and row.state == "open"
    assert b"48 hours" in github.branch_files(DRAFT)["policies.md"]
    assert NEW.encode() in github.branch_files(DRAFT)["faqs.yaml"]


def test_a_reviewer_s_edit_on_github_before_the_merge_leaves_no_draft(world, github):
    """Codex on #112: a commit made on the PR branch on GitHub isn't a Wingman save; after the
    merge the draft is cleared, not kept as a draft that undoes the reviewer's change."""
    save(world)
    publish(world)
    files = dict(github.branch_files(DRAFT))
    files["policies.md"] = files["policies.md"].replace(b"48 hours", b"24 hours")
    github.push("r" * 40, files, branch=DRAFT)  # the reviewer's commit on the PR branch
    merge = github.merge(101)

    follow(world)

    assert world.holder.live_commit == merge
    assert draft(world) is None and len(published_events(world)) == 1
    live = world.client.get("/api/knowledge/files/policies.md", headers=AUTH).json()["text"]
    assert "24 hours" in live


def test_a_reversal_saved_after_a_squash_merge_went_live_is_kept(world, github):
    """Codex on #112: once the merge is live, a file saved back to its pre-merge text is a
    real edit. A save first finishes a merged PR, so it starts a new draft on the merged
    knowledge rather than landing on the published one."""
    save(world, name="policies.md", old="48 hours", new="72 hours")
    publish(world)
    merge = github.merge(101)
    world.holder.sync()
    save(world, name="policies.md", old="72 hours", new="48 hours")

    row = draft(world)
    assert row is not None and row.base_commit == merge and row.changed == ["policies.md"]
    assert "48 hours" in row.files["policies.md"]
    assert [p.state for p in pulls(world)] == ["merged"] and len(published_events(world)) == 1
    follow(world)
    assert draft(world) is not None and len(published_events(world)) == 1


def test_a_save_racing_a_merge_is_refused_not_lost(world, github, monkeypatch):
    """The PR merges between the save's first check and its commit: the save is refused
    (nothing committed), and the next save goes onto a new draft."""
    save(world)
    publish(world)
    store = world.holder.drafts
    monkeypatch.setattr(store, "_finish_merged", lambda: github.merge(101) and None)
    r = world.client.get("/api/knowledge/files/faqs.yaml", headers=AUTH).json()
    put = world.client.put(
        "/api/knowledge/files/faqs.yaml",
        headers=AUTH,
        json={"text": r["text"].replace(NEW, "Free parking"), "revision": r["revision"]},
    )
    assert put.status_code == 409, put.text
    assert "merged" in put.text
    assert b"Free parking" not in github.branch_files("master")["faqs.yaml"]


def test_a_reviewer_s_commit_survives_the_owner_s_next_save(world, github):
    """Codex on #106: a save after a reviewer pushed to the published draft's branch builds on
    the branch's head (a fast-forward), so the reviewer's change to another file stays."""
    save(world)
    publish(world)
    files = dict(github.branch_files(DRAFT))
    files["policies.md"] = files["policies.md"].replace(b"48 hours", b"24 hours")
    github.push("r" * 40, files, branch=DRAFT)

    save(world, old="Paid parking", new="Paid valet parking")

    branch = github.branch_files(DRAFT)
    assert b"24 hours" in branch["policies.md"]
    assert b"Paid valet parking" in branch["faqs.yaml"]
    assert "r" * 40 in github._ancestors(github.refs[DRAFT])
    # The draft now carries the reviewer's change too, so the page shows what the PR holds.
    opened = world.client.get("/api/knowledge/files/policies.md", headers=AUTH).json()
    assert "24 hours" in opened["text"] and opened["draft"] is True


def test_a_save_over_a_reviewer_s_edit_of_the_same_file_is_refused(world, github):
    save(world)
    publish(world)
    before = world.client.get("/api/knowledge/files/faqs.yaml", headers=AUTH).json()
    files = dict(github.branch_files(DRAFT))
    files["faqs.yaml"] = files["faqs.yaml"].replace(b"Paid parking", b"Free parking")
    github.push("r" * 40, files, branch=DRAFT)

    put = world.client.put(
        "/api/knowledge/files/faqs.yaml",
        headers=AUTH,
        json={"text": before["text"] + "\n# more\n", "revision": before["revision"]},
    )

    assert put.status_code == 409, put.text
    assert github.refs[DRAFT] == "r" * 40
    again = world.client.get("/api/knowledge/files/faqs.yaml", headers=AUTH).json()
    assert "Free parking" in again["text"]


def test_a_base_move_after_publishing_is_merged_into_the_pr_branch(world, github):
    """A published draft's branch is never rebuilt on the new base (that would drop a
    reviewer's commit): the base is merged into it on GitHub."""
    save(world)
    publish(world)
    files = dict(github.branch_files(DRAFT))
    files["policies.md"] = files["policies.md"].replace(b"48 hours", b"24 hours")
    github.push("r" * 40, files, branch=DRAFT)
    base = dict(github.branch_files("master"))
    base["settings.yaml"] = base["settings.yaml"] + b"# a base change\n"
    github.push("b" * 40, base)

    world.holder.sync()

    branch = github.branch_files(DRAFT)
    assert b"24 hours" in branch["policies.md"]
    assert b"Paid parking" in branch["faqs.yaml"]
    assert b"# a base change" in branch["settings.yaml"]
    assert {"r" * 40, "b" * 40} <= set(github._ancestors(github.refs[DRAFT]))
    row = draft(world)
    assert row.base_commit == "b" * 40 and row.head_commit == github.refs[DRAFT]


def test_publish_checks_the_draft_again_first(world, github, monkeypatch):
    """Codex on #106: with offerings_url the draft can stop passing with no commit (the API
    dropped an offering it names); Publish checks it again rather than trusting the row."""
    from wingman_leads.knowledge.holder import KnowledgeError

    save(world)

    def failing(raw):
        raise KnowledgeError(["path.yaml: offering 'ev9' is not in the offerings"])

    monkeypatch.setattr(world.holder, "check_set", failing)
    r = publish(world)

    assert r.status_code == 409 and r.json()["error"]["code"] == "draft_failing"
    assert "ev9" in r.json()["error"]["problems"][0]
    assert github.pulls == {} and pulls(world) == []
    assert draft(world).problems == ["path.yaml: offering 'ev9' is not in the offerings"]


def test_resolving_a_published_conflict_brings_the_base_into_the_pr(world, github):
    """Codex on #106: saving a conflicted file of a published draft again commits the
    resolution with the new base in its history (merged by GitHub), keeping a reviewer's
    commit, so the PR can be merged."""
    save(world)
    publish(world)
    files = dict(github.branch_files(DRAFT))
    files["policies.md"] = files["policies.md"].replace(b"48 hours", b"24 hours")
    github.push("r" * 40, files, branch=DRAFT)
    base = dict(github.branch_files("master"))
    base["faqs.yaml"] = base["faqs.yaml"].replace(OLD.encode(), b"No parking at all", 1)
    base["settings.yaml"] = base["settings.yaml"] + b"# a base change\n"
    github.push("b" * 40, base)
    world.holder.sync()
    assert draft(world).state == "conflict"

    save(world, old="Paid parking", new="Paid valet parking")

    row = draft(world)
    assert row.state == "open" and row.base_commit == "b" * 40
    assert row.head_commit == github.refs[DRAFT]
    ancestry = set(github._ancestors(github.refs[DRAFT]))
    assert {"r" * 40, "b" * 40} <= ancestry
    branch = github.branch_files(DRAFT)
    assert b"Paid valet parking" in branch["faqs.yaml"]
    assert b"24 hours" in branch["policies.md"]
    assert b"# a base change" in branch["settings.yaml"]
    assert not any(ref.startswith("wingman/merge") for ref in github.refs)
    # Nothing left to merge: the next sync's merge of the base is a no-op.
    world.holder.sync()
    assert github.refs[DRAFT] == row.head_commit


def test_publish_clears_a_failure_once_the_draft_passes_again(world, github, monkeypatch):
    """Codex on #106: a check failure stored by Publish (the offerings API was down) is
    checked again on the next Publish, not trusted."""
    from wingman_leads.knowledge.holder import KnowledgeError

    save(world)
    real = world.holder.check_set

    def failing(raw):
        raise KnowledgeError(["offerings: the API did not answer"])

    monkeypatch.setattr(world.holder, "check_set", failing)
    assert publish(world).status_code == 409
    monkeypatch.setattr(world.holder, "check_set", real)

    r = publish(world)

    assert r.status_code == 201, r.text
    assert draft(world).problems == []


def test_two_published_conflicts_resolved_one_save_at_a_time(world, github):
    """Codex on #106: the first resolution stays on the old base while the other file still
    conflicts; the second save brings the base in with both resolutions."""
    save(world)
    save(world, name="policies.md", old="48 hours", new="72 hours")
    publish(world)
    base = dict(github.branch_files("master"))
    base["faqs.yaml"] = base["faqs.yaml"].replace(OLD.encode(), b"No parking at all", 1)
    base["policies.md"] = base["policies.md"].replace(b"48 hours", b"12 hours")
    github.push("b" * 40, base)
    world.holder.sync()
    assert draft(world).conflicts == ["faqs.yaml", "policies.md"]

    save(world, old="Paid parking", new="Paid valet parking")
    assert draft(world).conflicts == ["policies.md"]
    save(world, name="policies.md", old="72 hours", new="96 hours")

    row = draft(world)
    assert row.state == "open" and row.base_commit == "b" * 40
    assert "b" * 40 in github._ancestors(github.refs[DRAFT])
    branch = github.branch_files(DRAFT)
    assert b"Paid valet parking" in branch["faqs.yaml"]
    assert b"96 hours" in branch["policies.md"]


def test_a_published_conflict_outside_the_knowledge_files_is_left_to_github(world, github):
    save(world)
    publish(world)
    files = dict(github.branch_files(DRAFT)) | {"notes.txt": b"the reviewer's notes\n"}
    github.push("r" * 40, files, branch=DRAFT)
    base = dict(github.branch_files("master")) | {"notes.txt": b"the base's notes\n"}
    base["faqs.yaml"] = base["faqs.yaml"].replace(OLD.encode(), b"No parking at all", 1)
    github.push("b" * 40, base)
    world.holder.sync()
    r = world.client.get("/api/knowledge/files/faqs.yaml", headers=AUTH).json()

    put = world.client.put(
        "/api/knowledge/files/faqs.yaml",
        headers=AUTH,
        json={"text": r["text"] + "\n# resolved\n", "revision": r["revision"]},
    )

    assert put.status_code == 409 and put.json()["error"]["code"] == "conflict", put.text
    assert "Resolve it on GitHub" in put.json()["error"]["message"]
    assert github.refs[DRAFT] == "r" * 40
    assert not any(ref.startswith("wingman/merge") for ref in github.refs)


def test_a_new_draft_after_a_published_one_is_discarded_gets_its_own_pr(world, github):
    """Codex on #106: discarding a published draft retires its PR row, so the next draft on
    the same branch opens a PR of its own instead of answering with the old one."""
    save(world)
    assert publish(world).status_code == 201
    assert world.client.delete("/api/knowledge/draft", headers=AUTH).status_code == 204
    assert [p.state for p in pulls(world)] == ["closed"]

    save(world)
    r = publish(world)

    assert r.status_code == 201, r.text
    assert len(github.pulls) == 2
    assert [p.state for p in pulls(world)] == ["closed", "open"]
