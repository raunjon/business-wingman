"""Knowledge drafts on the dashboard and the API (BW-113): in repo mode an edit or restore is a
commit on the draft branch, checked first, never live; GitHub's answer decides what is recorded;
a new live commit rebases the draft; discard deletes the branch."""

import logging
import shutil
from pathlib import Path

import httpx
import pytest
from github_fake import REPO, TOKEN, GitHub
from sqlalchemy import select
from world import EVENTCO, World

from wingman_leads.core.live import cursor
from wingman_leads.db.models import Event, KnowledgeDraft, KnowledgeVersion
from wingman_leads.knowledge.drafts import UNKNOWN_OUTCOME
from wingman_leads.knowledge.github import GitHubClient
from wingman_leads.knowledge.holder import KnowledgeHolder, KnowledgeRepo
from wingman_leads.knowledge.loader import FILES, file_version

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
DRAFT = "wingman/draft"
PARKING = (b"limited street parking", b"Paid parking")


def example_files() -> dict[str, bytes]:
    return {n: (EVENTCO / n).read_bytes() for n in FILES if (EVENTCO / n).exists()}


def edited(content: bytes, old: bytes, new: bytes) -> bytes:
    assert old in content
    return content.replace(old, new, 1)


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


def put(world, name: str, content: bytes, revision: str | None = None):
    if revision is None:
        revision = world.client.get(f"/api/knowledge/files/{name}", headers=AUTH).json()["revision"]
    return world.client.put(
        f"/api/knowledge/files/{name}",
        headers=AUTH,
        json={"text": content.decode(), "revision": revision},
    )


def draft_row(world) -> KnowledgeDraft | None:
    with world.factory() as s:
        return s.scalars(select(KnowledgeDraft)).first()


def draft_events(world) -> list[dict]:
    with world.factory() as s:
        return [
            e.payload["data"]
            for e in s.scalars(select(Event).order_by(Event.id))
            if e.type == "knowledge.draft_changed"
        ]


# -- saving --------------------------------------------------------------------------------------


def test_an_editor_save_commits_to_the_draft_branch_and_leaves_live_alone(world, github, folder):
    before = (folder / "faqs.yaml").read_bytes()
    live, versions = world.holder.current.version, _versions(world)
    new = edited(before, *PARKING)

    r = world.client.post(
        "/knowledge/edit",
        data={"file": "faqs.yaml", "content": new.decode(), "opened": file_version(before)},
    )

    assert r.status_code == 303
    assert github.branch_files(DRAFT)["faqs.yaml"] == new
    assert github.parents[github.refs[DRAFT]] == github.head  # built on the live commit
    message, author = github.messages[github.refs[DRAFT]]
    assert "faqs.yaml" in message
    assert author == {"name": "Wingman", "email": "wingman@users.noreply.github.com"}
    # Nothing live moved: not the folder, not the version, not the versions kept.
    assert (folder / "faqs.yaml").read_bytes() == before
    assert world.holder.current.version == live
    assert _versions(world) == versions
    row = draft_row(world)
    assert (row.base_commit, row.head_commit) == (github.head, github.refs[DRAFT])
    assert row.changed == ["faqs.yaml"] and row.state == "open"
    assert draft_events(world) == [
        {"files": ["faqs.yaml"], "version": row.version, "checks": "passed", "state": "open"}
    ]

    page = world.client.get(r.headers["location"]).text
    assert "Saved to the draft" in page
    assert "Showing the draft's copy of this file." in page
    assert "Paid parking" in page


def test_the_knowledge_page_shows_the_draft_with_its_diff(world, github):
    assert world.client.get("/knowledge").text.count('id="draft-empty"') == 1
    put(world, "faqs.yaml", edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING))

    page = world.client.get("/knowledge").text

    assert 'id="knowledge-draft"' in page and 'id="draft-empty"' not in page
    assert f"https://github.com/{REPO}/tree/{DRAFT}" in page
    assert github.refs[DRAFT][:7] in page
    assert '<span class="diff-add">+' in page and "Paid parking" in page
    assert '<span class="diff-del">-' in page
    assert "Discard the draft" in page


def test_the_api_save_answers_with_the_drafts_version_and_reads_back_the_draft(world, github):
    new = edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING)
    live = world.holder.current.version

    r = put(world, "faqs.yaml", new)

    assert r.status_code == 200, r.text
    assert r.json()["draft"] is True
    assert r.json()["version"] == draft_row(world).version != live
    one = world.client.get("/api/knowledge/files/faqs.yaml", headers=AUTH).json()
    assert one["draft"] is True and one["text"] == new.decode()
    assert one["revision"] == file_version(new)
    listed = world.client.get("/api/knowledge", headers=AUTH).json()
    assert {f["name"]: f["draft"] for f in listed["files"]}["faqs.yaml"] is True
    assert listed["version"] == live

    body = world.client.get("/api/knowledge/draft", headers=AUTH).json()
    assert body["branch"] == DRAFT and body["state"] == "open"
    assert body["head_commit"] == github.refs[DRAFT]
    assert body["head_url"] == f"https://github.com/{REPO}/commit/{github.refs[DRAFT]}"
    assert [f["name"] for f in body["files"]] == ["faqs.yaml"]
    assert "+" in body["files"][0]["diff"] and "Paid parking" in body["files"][0]["diff"]


def test_a_second_save_builds_on_the_draft(world, github):
    faqs = edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING)
    put(world, "faqs.yaml", faqs)
    first = github.refs[DRAFT]
    policies = (EVENTCO / "policies.md").read_bytes() + b"\n"

    assert put(world, "policies.md", policies).status_code == 200

    assert github.parents[github.refs[DRAFT]] == first
    files = github.branch_files(DRAFT)
    assert files["faqs.yaml"] == faqs and files["policies.md"] == policies
    assert draft_row(world).changed == ["faqs.yaml", "policies.md"]


def test_a_failing_file_commits_nothing(world, github):
    r = put(world, "faqs.yaml", b"faqs: [not, valid")

    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_knowledge"
    assert github.writes == []
    assert draft_row(world) is None and DRAFT not in github.refs


def test_a_stale_revision_is_refused(world, github):
    original = (EVENTCO / "faqs.yaml").read_bytes()
    put(world, "faqs.yaml", edited(original, *PARKING))
    head = github.refs[DRAFT]

    # Based on the live file, which the draft has changed since.
    r = put(world, "faqs.yaml", original + b"\n", revision=file_version(original))

    assert r.status_code == 409
    assert r.json()["error"]["code"] == "changed_since"
    assert github.refs[DRAFT] == head


@pytest.mark.parametrize("failure", ["refused", "timeout"])
def test_a_github_failure_leaves_no_record(world, github, failure):
    if failure == "refused":
        github.fail_writes = 403
    else:
        github.timeout_writes = True

    r = put(world, "faqs.yaml", edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING))

    assert r.status_code == 502
    assert r.json()["error"]["code"] == "github_failed"
    if failure == "timeout":
        assert r.json()["error"]["message"] == UNKNOWN_OUTCOME
    assert draft_row(world) is None and draft_events(world) == []

    page = world.client.post(
        "/knowledge/edit",
        data={
            "file": "faqs.yaml",
            "content": "x",
            "opened": file_version((EVENTCO / "faqs.yaml").read_bytes()),
        },
    )
    assert page.status_code in (422, 502)


# -- restore -------------------------------------------------------------------------------------


def test_a_restore_goes_to_the_draft_as_one_commit(world, github):
    put(world, "faqs.yaml", edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING))
    # Discard, then restore the first version kept: the live files exactly. Nothing to change.
    world.client.delete("/api/knowledge/draft", headers=AUTH)
    first = _versions(world)[0]
    with world.factory() as s:
        row = s.get(KnowledgeVersion, first)
        row.files = {**row.files, "policies.md": row.files["policies.md"] + "\n"}
        s.commit()
    writes = len(github.writes)

    r = world.client.post(f"/knowledge/versions/{first}/restore")

    assert r.status_code == 303
    assert "Restored into the draft" in world.client.get(r.headers["location"]).text
    commits = [w for w in github.writes[writes:] if w == ("POST", "/git/commits")]
    assert len(commits) == 1
    assert github.branch_files(DRAFT)["policies.md"].endswith(b"\n\n")
    assert draft_row(world).changed == ["policies.md"]
    assert world.holder.current.version != draft_row(world).version

    api = world.client.post(f"/api/knowledge/versions/{first}/restore", headers=AUTH)
    assert api.status_code == 200 and api.json()["draft"] is True


# -- discard -------------------------------------------------------------------------------------


def test_discard_deletes_the_branch_and_the_record(world, github):
    put(world, "faqs.yaml", edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING))

    r = world.client.post("/knowledge/draft/discard")

    assert r.status_code == 303
    assert DRAFT not in github.refs and draft_row(world) is None
    assert draft_events(world)[-1] == {
        "files": [],
        "version": None,
        "checks": "passed",
        "state": "discarded",
    }
    assert 'id="draft-empty"' in world.client.get("/knowledge").text
    gone = world.client.delete("/api/knowledge/draft", headers=AUTH)
    assert gone.status_code == 404 and gone.json()["error"]["code"] == "no_draft"


def test_discard_on_the_api_and_a_github_failure_keeps_both(world, github):
    put(world, "faqs.yaml", edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING))
    github.fail_writes = 500

    r = world.client.delete("/api/knowledge/draft", headers=AUTH)

    assert r.status_code == 502
    assert DRAFT in github.refs and draft_row(world) is not None
    assert "Not discarded" in world.client.post("/knowledge/draft/discard").text

    github.fail_writes = None
    assert world.client.delete("/api/knowledge/draft", headers=AUTH).status_code == 204
    assert DRAFT not in github.refs and draft_row(world) is None


# -- a new live commit ---------------------------------------------------------------------------


def test_a_new_base_carries_an_untouched_draft_file_over(world, github):
    faqs = edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING)
    put(world, "faqs.yaml", faqs)
    policies = (EVENTCO / "policies.md").read_bytes() + b"\n"
    github.push("b" * 40, {**example_files(), "policies.md": policies})

    assert world.client.post("/api/knowledge/reload", headers=AUTH).status_code == 200

    row = draft_row(world)
    assert row.base_commit == "b" * 40 and row.state == "open"
    assert github.parents[github.refs[DRAFT]] == "b" * 40
    files = github.branch_files(DRAFT)
    assert files["faqs.yaml"] == faqs and files["policies.md"] == policies
    assert draft_events(world)[-1]["state"] == "open"


def test_a_file_changed_on_both_sides_marks_a_conflict_until_saved_again(world, github):
    put(world, "faqs.yaml", edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING))
    head = github.refs[DRAFT]
    theirs = edited((EVENTCO / "faqs.yaml").read_bytes(), b"limited street parking", b"valet")
    github.push("b" * 40, {**example_files(), "faqs.yaml": theirs})

    world.client.post("/api/knowledge/reload", headers=AUTH)

    row = draft_row(world)
    assert row.state == "conflict" and row.conflicts == ["faqs.yaml"]
    assert github.refs[DRAFT] == head  # the branch is kept as it was
    assert draft_events(world)[-1]["state"] == "conflict"
    assert 'id="draft-conflicts"' in world.client.get("/knowledge").text
    assert world.client.get("/api/knowledge/draft", headers=AUTH).json()["conflicts"] == [
        "faqs.yaml"
    ]

    # Saving the file again takes the owner's version, on the new base.
    mine = world.client.get("/api/knowledge/files/faqs.yaml", headers=AUTH).json()
    assert mine["draft"] is True
    r = put(world, "faqs.yaml", (mine["text"] + "\n").encode(), mine["revision"])

    assert r.status_code == 200, r.text
    row = draft_row(world)
    assert row.state == "open" and row.conflicts == [] and row.base_commit == "b" * 40
    assert github.parents[github.refs[DRAFT]] == "b" * 40


def test_a_draft_the_new_base_matches_is_removed(world, github):
    faqs = edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING)
    put(world, "faqs.yaml", faqs)
    github.push("b" * 40, {**example_files(), "faqs.yaml": faqs})

    world.client.post("/api/knowledge/reload", headers=AUTH)

    assert draft_row(world) is None and DRAFT not in github.refs
    assert draft_events(world)[-1]["state"] == "discarded"


# -- live updates and modes ----------------------------------------------------------------------


def test_a_draft_change_moves_the_live_cursor_and_redraws_the_page(world):
    page = world.client.get("/knowledge").text
    state = page.split("/knowledge/live?s=")[1].split('"')[0]
    with world.factory() as s:
        before = cursor(s)
    assert world.client.get(f"/knowledge/live?s={state}").status_code == 204

    put(world, "faqs.yaml", edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING))

    with world.factory() as s:
        assert cursor(s).knowledge_draft != before.knowledge_draft
    assert world.client.get(f"/knowledge/live?s={state}").headers.get("HX-Refresh") == "true"


def test_without_a_repo_there_are_no_drafts(tmp_path):
    w = World(tmp_path, api_key=KEY)
    w.login()
    try:
        r = w.client.get("/api/knowledge/draft", headers=AUTH)
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_from_repo"
        assert w.client.post("/knowledge/draft/discard").status_code == 404
        assert "knowledge-draft" not in w.client.get("/knowledge").text
        assert w.holder.drafts is None
    finally:
        w.engine.dispose()


def test_the_token_never_reaches_the_draft_pages_or_events(world, caplog):
    put(world, "faqs.yaml", edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING))
    seen = [
        world.client.get("/knowledge").text,
        world.client.get("/api/knowledge/draft", headers=AUTH).text,
        str(draft_events(world)),
        caplog.text,
    ]
    for text in seen:
        assert TOKEN not in text


def _versions(world) -> list[int]:
    with world.factory() as s:
        return list(s.scalars(select(KnowledgeVersion.id).order_by(KnowledgeVersion.id)))


def test_the_offerings_form_shows_and_writes_dates_in_the_drafts_timezone(world, github):
    """A draft that moves settings.yaml to another timezone: the form shows an offset-bearing
    date in that zone, and a save writes it so the instant doesn't move."""
    settings = (EVENTCO / "settings.yaml").read_bytes()
    assert put(world, "settings.yaml", edited(settings, b"Asia/Kolkata", b"UTC")).status_code == 200
    offerings = (EVENTCO / "offerings.yaml").read_bytes()
    assert (
        put(
            world,
            "offerings.yaml",
            edited(offerings, b"starts_at: 2026-12-19T19:00", b"starts_at: 2026-12-19T19:00+05:30"),
        ).status_code
        == 200
    )

    page = world.client.get("/knowledge/form?file=offerings.yaml").text

    assert "2026-12-19T13:30" in page and "2026-12-19T19:00" not in page


def test_an_existing_draft_keeps_its_branch_when_the_setting_changes(world, github):
    put(world, "faqs.yaml", edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING))
    world.holder.drafts.branch = "renamed/draft"  # KNOWLEDGE_DRAFT_BRANCH changed and restarted

    policies = (EVENTCO / "policies.md").read_bytes() + b"\n"
    assert put(world, "policies.md", policies).status_code == 200

    assert "renamed/draft" not in github.refs
    assert github.branch_files(DRAFT)["policies.md"] == policies
    assert draft_row(world).branch == DRAFT
    assert world.client.delete("/api/knowledge/draft", headers=AUTH).status_code == 204
    assert DRAFT not in github.refs


def test_a_refused_branch_delete_keeps_the_draft(world, github):
    put(world, "faqs.yaml", edited((EVENTCO / "faqs.yaml").read_bytes(), *PARKING))
    github.fail_writes = 422  # GitHub refuses the delete (not because the branch is gone)

    r = world.client.delete("/api/knowledge/draft", headers=AUTH)

    assert r.status_code == 502
    assert DRAFT in github.refs and draft_row(world) is not None
