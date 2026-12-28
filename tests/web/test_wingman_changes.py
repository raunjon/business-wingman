"""Wingman's own knowledge changes in repo mode (BW-116): a templates refresh, a setup approval and
Meta's decision on a submitted template each open their own pull request, apart from the owner's
draft, and go live only when it is merged."""

import re
import shutil
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from github_fake import REPO, TOKEN, GitHub
from setup_world import PROPOSAL, response, save_proposal, tool_use, unlabelled_folder
from sqlalchemy import select
from test_setup_page import StubClient
from test_templates_page import FakeSource, hello
from world import EVENTCO, World

from wingman_leads.db.models import Event, KnowledgeDraft, KnowledgePull
from wingman_leads.knowledge.github import GitHubClient
from wingman_leads.knowledge.holder import KnowledgeHolder, KnowledgeRepo
from wingman_leads.knowledge.loader import FILES, load_templates
from wingman_leads.setup_agent import submission

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
BRANCH = re.compile(r"wingman/templates_refresh-\d{8}-\d{4}-\d+")


def files_of(folder: Path) -> dict[str, bytes]:
    return {n: (folder / n).read_bytes() for n in FILES if (folder / n).exists()}


def make(tmp_path: Path, source_folder: Path, *, source=None, **kwargs):
    github = GitHub(files_of(source_folder))
    live = tmp_path / "live"
    shutil.copytree(source_folder, live)
    client = GitHubClient(REPO, TOKEN, client=httpx.Client(transport=httpx.MockTransport(github)))
    holder = KnowledgeHolder(live, repo=KnowledgeRepo(client))
    w = World(
        tmp_path,
        holder=holder,
        api_key=KEY,
        events=True,
        templates_source=source or FakeSource(),
        **kwargs,
    )
    w.login()
    return w, github, live


@pytest.fixture
def setup(tmp_path):
    w, github, live = make(tmp_path, EVENTCO, source=FakeSource(hello()))
    yield w, github, live
    w.engine.dispose()


def pulls(world) -> list[KnowledgePull]:
    with world.factory() as s:
        return list(s.scalars(select(KnowledgePull).order_by(KnowledgePull.id)))


def published(world) -> list[dict]:
    with world.factory() as s:
        return [
            e.payload["data"]
            for e in s.scalars(select(Event).order_by(Event.id))
            if e.type == "knowledge.published"
        ]


def test_a_refresh_opens_its_own_pr_and_leaves_live_alone(setup):
    world, github, live = setup
    version, on_disk = world.holder.current.version, (live / "templates.yaml").read_bytes()

    r = world.client.post("/api/knowledge/templates/refresh", headers=AUTH)

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["version"] == version and body["pull"]["number"] == 101
    [pull] = pulls(world)
    assert pull.kind == "templates_refresh" and BRANCH.fullmatch(pull.branch)
    pr = github.pulls[101]
    assert (pr["head"], pr["base"]) == (pull.branch, "master")
    assert "templates.yaml" in pr["body"] and "WhatsApp" in pr["body"]
    # Only templates.yaml changed on the branch.
    branch_files = github.branch_files(pull.branch)
    changed = [n for n in FILES if branch_files.get(n) != github.branch_files("master").get(n)]
    assert changed == ["templates.yaml"] and b"name: hello" in branch_files["templates.yaml"]
    assert world.holder.current.version == version
    assert (live / "templates.yaml").read_bytes() == on_disk
    with world.factory() as s:
        assert s.scalars(select(KnowledgeDraft)).first() is None  # apart from the draft


def test_the_page_says_which_pr_it_opened_and_lists_it(setup):
    world, github, _ = setup
    page = world.client.post("/knowledge/templates/refresh")
    assert page.status_code == 200
    assert 'id="refresh-pr"' in page.text and "PR #101" in page.text
    knowledge = world.client.get("/knowledge").text
    assert 'id="wingman-changes"' in knowledge and "templates refreshed from WhatsApp" in knowledge
    assert 'href="https://github.com/acme/knowledge/pull/101"' in knowledge


def test_a_second_refresh_adds_to_the_open_pr(setup):
    world, github, _ = setup
    world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    [pull] = pulls(world)
    first = github.refs[pull.branch]
    world.client.app.state.deps.templates_source.templates.append(hello(name="goodbye"))

    r = world.client.post("/api/knowledge/templates/refresh", headers=AUTH)

    assert r.status_code == 200 and r.json()["pull"]["number"] == 101
    assert len(github.pulls) == 1 and len(pulls(world)) == 1
    head = github.refs[pull.branch]
    assert head != first and github.parents[head] == first
    assert b"name: goodbye" in github.branch_files(pull.branch)["templates.yaml"]
    assert b"name: hello" in github.branch_files(pull.branch)["templates.yaml"]


def test_a_change_that_fails_its_checks_opens_nothing(setup):
    world, github, _ = setup
    _, opened = world.holder.read_change_file("templates_refresh", "templates.yaml")
    result = world.holder.write_change(
        "templates_refresh", "templates.yaml", b"- name: [broken", opened, "t", "why"
    )
    assert not result.ok and result.errors
    assert pulls(world) == [] and github.pulls == {}
    assert [w for w in github.writes if w[1] != "/git/blobs"] == []


def test_a_merge_goes_live_by_the_sync_and_rebases_the_draft(setup):
    world, github, live = setup
    text = world.client.get("/api/knowledge/files/faqs.yaml", headers=AUTH).json()
    world.client.put(
        "/api/knowledge/files/faqs.yaml",
        headers=AUTH,
        json={
            "text": text["text"].replace("limited street parking", "Paid parking", 1),
            "revision": text["revision"],
        },
    )
    world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    merge = github.merge(101)

    world.holder.sync()
    world.holder.drafts.follow()

    assert world.holder.live_commit == merge
    assert b"name: hello" in (live / "templates.yaml").read_bytes()
    with world.factory() as s:
        row = s.scalars(select(KnowledgeDraft)).first()
    assert row is not None and row.base_commit == merge and row.changed == ["faqs.yaml"]
    assert [p.state for p in pulls(world)] == ["merged"]
    [event] = published(world)
    assert event["kind"] == "templates_refresh" and event["commit"] == merge


def test_a_github_failure_leaves_no_record_pointing_at_nothing(setup):
    world, github, _ = setup
    github.fail_writes = 403
    r = world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    assert r.status_code == 502 and r.json()["error"]["code"] == "github_failed"
    assert pulls(world) == []

    github.fail_writes = None
    github.timeout_writes = True
    r = world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    assert r.status_code == 502
    assert [p.state for p in pulls(world)] == ["opening"]
    github.timeout_writes = False
    world.holder.drafts.follow()  # GitHub never saw it: the reservation goes
    assert pulls(world) == []
    assert world.client.post("/api/knowledge/templates/refresh", headers=AUTH).status_code == 200
    assert [p.state for p in pulls(world)] == ["open"]


def test_a_timeout_on_create_is_found_by_branch(setup):
    world, github, _ = setup
    github.timeout_after_pull = True
    assert world.client.post("/api/knowledge/templates/refresh", headers=AUTH).status_code == 502
    world.holder.drafts.follow()
    assert [(p.state, p.number) for p in pulls(world)] == [("open", 101)]
    assert len(github.pulls) == 1


def test_a_setup_approval_opens_a_pr_per_kind(tmp_path):
    folder = unlabelled_folder(tmp_path / "src")
    world, github, live = make(tmp_path, folder)
    try:
        pid = save_proposal(world, live)
        version = world.holder.current.version

        r = world.client.post(f"/api/setup/proposals/{pid}/approve-all", headers=AUTH)

        assert r.status_code == 200, r.text
        kinds = sorted(p["number"] for p in r.json()["pulls"])
        assert kinds == [101, 102]
        assert sorted(p.kind for p in pulls(world)) == ["setup_path", "setup_templates"]
        by_kind = {p.kind: p for p in pulls(world)}
        assert "path.yaml" in github.branch_files(by_kind["setup_path"].branch)
        templates = github.branch_files(by_kind["setup_templates"].branch)["templates.yaml"]
        assert templates != github.branch_files("master")["templates.yaml"]
        assert "path.yaml" not in github.branch_files(by_kind["setup_templates"].branch)
        assert world.holder.current.version == version and not (live / "path.yaml").exists()
        page = world.client.get("/setup").text
        assert 'id="setup-pulls"' in page and "PR #101" in page
    finally:
        world.engine.dispose()


def test_meta_s_decision_opens_a_template_submission_pr(setup):
    world, github, live = setup
    before = (live / "templates.yaml").read_bytes()
    update = submission.TemplateUpdate(
        meta_id=None, name="event_welcome", language="en", status="paused"
    )
    with world.factory() as session:
        submission.apply(session, world.holder, update, datetime(2026, 12, 28, tzinfo=UTC))

    [pull] = pulls(world)
    assert pull.kind == "template_submission" and pull.state == "open"
    assert b"status: paused" in github.branch_files(pull.branch)["templates.yaml"]
    assert (live / "templates.yaml").read_bytes() == before


def test_without_a_repo_each_writer_saves_live(tmp_path):
    folder = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, folder)
    w = World(
        tmp_path,
        holder=KnowledgeHolder(folder),
        api_key=KEY,
        templates_source=FakeSource(hello()),
    )
    w.login()
    try:
        version = w.holder.current.version
        r = w.client.post("/api/knowledge/templates/refresh", headers=AUTH)
        assert r.status_code == 200 and r.json()["pull"] is None
        assert r.json()["version"] != version
        assert b"name: hello" in (folder / "templates.yaml").read_bytes()
        assert "wingman-changes" not in w.client.get("/knowledge").text
    finally:
        w.engine.dispose()


def test_a_setup_run_opens_no_refresh_pr(tmp_path):
    """A run only proposes: in repo mode it reads templates.yaml as it is, as `wingman setup`
    does, rather than opening a refresh pull request every time it runs."""
    claude = StubClient(response(tool_use("record_proposal", PROPOSAL, "t1")))
    source = FakeSource(hello())
    world, github, _ = make(tmp_path, EVENTCO, source=source, claude=claude)
    try:
        assert world.client.post("/setup/run").status_code == 303
        world.client.app.state.setup_runner.join(timeout=10)
        assert pulls(world) == [] and github.pulls == {} and source.calls == 0
        assert "EventCo closes on a call." in world.client.get("/setup").text
    finally:
        world.engine.dispose()


def _refresh_again(world, name):
    world.client.app.state.deps.templates_source.templates.append(hello(name=name))
    return world.client.post("/api/knowledge/templates/refresh", headers=AUTH)


def test_a_change_after_its_pr_merged_opens_a_new_pr(setup):
    """Codex P1: a PR merged before Wingman noticed must not take another commit (its branch
    recreated, the change never merged): the next change finishes the merge and opens anew."""
    world, github, live = setup
    world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    first = pulls(world)[0].branch
    merge = github.merge(101, delete_branch=True)

    r = _refresh_again(world, "goodbye")

    assert r.status_code == 200, r.text
    assert r.json()["pull"]["number"] == 102
    assert first not in github.refs  # not recreated
    assert [p.state for p in pulls(world)] == ["merged", "open"]
    assert world.holder.live_commit == merge
    assert b"name: goodbye" in github.branch_files(github.pulls[102]["head"])["templates.yaml"]


def test_a_merge_between_reading_and_writing_is_refused(setup):
    world, github, _ = setup
    world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    branch = pulls(world)[0].branch
    content, opened = world.holder.read_change_file("templates_refresh", "templates.yaml")
    github.merge(101, delete_branch=True)

    result = world.holder.write_change(
        "templates_refresh", "templates.yaml", content + b"\n", opened, "t", "why"
    )

    assert not result.ok
    assert branch not in github.refs and len(github.pulls) == 1


def test_a_reviewers_commit_on_the_pr_is_kept(setup):
    """Codex P1: a commit pushed to Wingman's PR on GitHub isn't overwritten by the next
    change, whether it lands before the change reads the branch or while it writes."""
    world, github, _ = setup
    world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    branch = pulls(world)[0].branch
    files = github.branch_files(branch)
    github.push("r" * 40, {**files, "faqs.yaml": files["faqs.yaml"] + b"\n# reviewed\n"}, branch)

    assert _refresh_again(world, "goodbye").status_code == 200
    after = github.branch_files(branch)
    assert after["faqs.yaml"].endswith(b"# reviewed\n")
    assert b"name: goodbye" in after["templates.yaml"]

    # A push after the change read the branch: the write commits on top of it.
    content, opened = world.holder.read_change_file("templates_refresh", "templates.yaml")
    files = github.branch_files(branch)
    github.push("s" * 40, {**files, "business.md": files["business.md"] + b"\nMore.\n"}, branch)
    result = world.holder.write_change(
        "templates_refresh", "templates.yaml", content + b"\n", opened, "t", "why"
    )
    assert result.ok, result.errors
    assert github.branch_files(branch)["business.md"].endswith(b"More.\n")
    assert github.parents[github.refs[branch]] == "s" * 40


def test_a_push_racing_the_write_is_not_overwritten(setup):
    world, github, _ = setup
    world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    branch = pulls(world)[0].branch
    content, opened = world.holder.read_change_file("templates_refresh", "templates.yaml")
    real = world.holder.drafts._writer.commit_files

    def push_meanwhile(*args, **kwargs):
        made = real(*args, **kwargs)
        files = github.branch_files(branch)
        github.push("t" * 40, {**files, "faqs.yaml": files["faqs.yaml"] + b"\n#x\n"}, branch)
        return made

    world.holder.drafts._writer.commit_files = push_meanwhile
    result = world.holder.write_change(
        "templates_refresh", "templates.yaml", content + b"\n", opened, "t", "why"
    )
    assert not result.ok
    assert github.refs[branch] == "t" * 40


def _with_template(files: dict[str, bytes], name: str) -> dict[str, bytes]:
    from wingman_leads.knowledge.loader import load_templates
    from wingman_leads.knowledge.templates_refresh import to_yaml

    templates = load_templates(files["templates.yaml"])
    return {**files, "templates.yaml": to_yaml([*templates, hello(name=name)])}


def test_an_open_pr_catches_up_with_templates_that_went_live_since(setup):
    """Codex P2: a change built on an open PR's branch must see templates that went live after
    the PR opened, or Meta's update for one is dropped; the branch takes the base in a merge
    commit, keeping the PR's own change."""
    world, github, live = setup
    when = datetime(2026, 12, 28, tzinfo=UTC)
    with world.factory() as session:
        submission.apply(
            session,
            world.holder,
            submission.TemplateUpdate(
                meta_id=None, name="event_welcome", language="en", status="paused"
            ),
            when,
        )
    [pull] = pulls(world)
    old_head = github.refs[pull.branch]
    github.push("n" * 40, _with_template(github.branch_files("master"), "newone"))
    world.holder.sync()
    assert b"name: newone" in (live / "templates.yaml").read_bytes()

    with world.factory() as session:
        submission.apply(
            session,
            world.holder,
            submission.TemplateUpdate(meta_id=None, name="newone", language="en", status="paused"),
            when,
        )

    assert [p.state for p in pulls(world)] == ["open"] and len(github.pulls) == 1
    text = github.branch_files(pull.branch)["templates.yaml"].decode()
    from wingman_leads.knowledge.loader import load_templates

    status = {t.name: t.status for t in load_templates(text.encode())}
    assert status["newone"] == "paused" and status["event_welcome"] == "paused"
    assert "n" * 40 in github._ancestors(github.refs[pull.branch])
    assert old_head in github._ancestors(github.refs[pull.branch])


def test_a_stale_proposal_is_refused_after_the_read_syncs_a_merge(tmp_path):
    """Codex P2: a merge the approval's read syncs (here a path change that went live with
    it) makes the proposal out of date; the refreshed revision must not let it through."""
    folder = unlabelled_folder(tmp_path / "src")
    world, github, live = make(tmp_path, folder)
    try:
        pid = save_proposal(world, live)
        items = world.client.get(f"/api/setup/proposals/{pid}", headers=AUTH).json()["items"]
        for item in [i["id"] for i in items if i["id"] != "path"]:
            one = world.client.post(
                f"/api/setup/proposals/{pid}/items/{item}/approve", headers=AUTH
            )
            assert one.status_code == 200, one.text
        merged = github.branch_files(github.pulls[101]["head"])
        path = (EVENTCO / "path.yaml").read_bytes()
        github.merge(101)
        github.push("p" * 40, {**merged, "path.yaml": path})

        r = world.client.post(f"/api/setup/proposals/{pid}/items/path/approve", headers=AUTH)

        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "out_of_date"
        assert len(github.pulls) == 1
    finally:
        world.engine.dispose()


def test_an_open_path_pr_takes_its_templates_prs_latest_head(tmp_path):
    """Codex P2: with both setup PRs open, an update to the path PR is checked and committed
    with the templates PR's newest changes (which the path may need), in a merge commit."""
    folder = unlabelled_folder(tmp_path / "src")
    world, github, live = make(tmp_path, folder)
    try:
        pid = save_proposal(world, live)
        assert (
            world.client.post(f"/api/setup/proposals/{pid}/approve-all", headers=AUTH).status_code
            == 200
        )
        by_kind = {p.kind: p for p in pulls(world)}
        content, opened = world.holder.read_change_file("setup_templates", "templates.yaml")
        more = _with_template({"templates.yaml": content}, "newone")["templates.yaml"]
        assert world.holder.write_change(
            "setup_templates", "templates.yaml", more, opened, "t", "why"
        ).ok
        templates_head = github.refs[by_kind["setup_templates"].branch]

        path, opened = world.holder.read_change_file("setup_path", "path.yaml")
        result = world.holder.write_change(
            "setup_path",
            "path.yaml",
            path + b"\n# again\n",
            opened,
            "t",
            "why",
            after="setup_templates",
        )

        assert result.ok, result.errors
        branch = by_kind["setup_path"].branch
        assert b"name: newone" in github.branch_files(branch)["templates.yaml"]
        assert github.branch_files(branch)["path.yaml"].endswith(b"# again\n")
        assert templates_head in github._ancestors(github.refs[branch])
    finally:
        world.engine.dispose()


def test_catching_up_keeps_every_file_that_went_live(setup):
    """Codex P1: catching an open PR up with the base must take the base's whole tree, not
    only the knowledge files, or merging the PR reverts the rest."""
    world, github, _ = setup
    world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    files = github.branch_files("master")
    faqs = files["faqs.yaml"] + b"\n# changed live\n"
    github.push("o" * 40, {**files, "faqs.yaml": faqs, "NOTES.md": b"kept\n"})
    world.holder.sync()

    assert _refresh_again(world, "goodbye").status_code == 200
    github.merge(101)

    master = github.branch_files("master")
    assert master.get("NOTES.md") == b"kept\n" and master["faqs.yaml"] == faqs
    names = [t.name for t in load_templates(master["templates.yaml"])]
    assert {"goodbye", "hello"} <= set(names)


def test_a_pr_that_conflicts_with_live_is_left_for_github(setup):
    """When the PR and live changed the same lines, GitHub can't merge them: the change is
    refused with what to do, and nothing moves."""
    world, github, _ = setup
    world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    branch = pulls(world)[0].branch
    head = github.refs[branch]
    github.push("c" * 40, _with_template(github.branch_files("master"), "newone"))
    world.holder.sync()

    r = _refresh_again(world, "goodbye")

    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    assert "Merge or close it on GitHub" in r.json()["error"]["message"]
    assert github.refs[branch] == head and len(github.pulls) == 1


def test_merging_the_templates_pr_leaves_the_path_approvable(tmp_path):
    """Review: a proposal stays current when what went live is what it opened a PR for."""
    folder = unlabelled_folder(tmp_path / "src")
    world, github, live = make(tmp_path, folder)
    try:
        pid = save_proposal(world, live)
        items = world.client.get(f"/api/setup/proposals/{pid}", headers=AUTH).json()["items"]
        for item in [i["id"] for i in items if i["id"] != "path"]:
            assert (
                world.client.post(
                    f"/api/setup/proposals/{pid}/items/{item}/approve", headers=AUTH
                ).status_code
                == 200
            )
        github.merge(101)
        world.holder.sync()

        r = world.client.post(f"/api/setup/proposals/{pid}/items/path/approve", headers=AUTH)

        assert r.status_code == 200, r.text
        assert [p["number"] for p in r.json()["pulls"]] == [102]
    finally:
        world.engine.dispose()


def test_a_path_pr_on_an_open_templates_pr_that_is_behind_live(setup):
    """Review: with no path PR yet, the read and the write start from the same place (the
    templates PR brought up to date), so the approval isn't refused on every try."""
    world, github, _ = setup
    content, opened = world.holder.read_change_file("setup_templates", "templates.yaml")
    more = _with_template({"templates.yaml": content}, "newone")["templates.yaml"]
    assert world.holder.write_change(
        "setup_templates", "templates.yaml", more, opened, "t", "why"
    ).ok
    files = github.branch_files("master")
    github.push("p" * 40, {**files, "path.yaml": files["path.yaml"] + b"\n# live edit\n"})
    world.holder.sync()

    path, opened = world.holder.read_change_file("setup_path", "path.yaml", after="setup_templates")
    result = world.holder.write_change(
        "setup_path", "path.yaml", path + b"\n# new\n", opened, "t", "why", after="setup_templates"
    )

    assert result.ok, result.errors
    branch = github.pulls[result.pull.number]["head"]
    assert github.branch_files(branch)["path.yaml"].endswith(b"# live edit\n\n# new\n")
    assert b"name: newone" in github.branch_files(branch)["templates.yaml"]


def test_a_pr_merged_while_the_change_is_written_does_not_swallow_it(setup):
    """Review: GitHub keeps a merged PR's branch by default, so a fast-forward onto it can
    succeed; the change is refused rather than reported as in the PR."""
    world, github, _ = setup
    world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    content, opened = world.holder.read_change_file("templates_refresh", "templates.yaml")
    real = world.holder.drafts._writer.commit_files

    def merge_meanwhile(*args, **kwargs):
        made = real(*args, **kwargs)
        github.merge(101, delete_branch=False)
        return made

    world.holder.drafts._writer.commit_files = merge_meanwhile
    result = world.holder.write_change(
        "templates_refresh", "templates.yaml", content + b"\n# late\n", opened, "t", "why"
    )
    world.holder.drafts._writer.commit_files = real

    assert not result.ok
    # Run again, it goes live with the merge first and opens a new PR.
    content, opened = world.holder.read_change_file("templates_refresh", "templates.yaml")
    again = world.holder.write_change(
        "templates_refresh", "templates.yaml", content + b"\n# late\n", opened, "t", "why"
    )
    assert again.ok and again.pull.number == 102


def test_meta_s_approval_is_not_called_live_while_only_in_a_pr(setup):
    """Review: a submitted template Meta approved is in templates.yaml only once its PR merges."""
    world, github, _ = setup
    from wingman_leads.db.models import TemplateDraft

    with world.factory() as session:
        row = TemplateDraft(
            purpose="thank_you",
            draft={"name": "thanks", "language": "en", "category": "utility", "body": "Thanks!"},
            meta_status="pending",
            meta_id="777",
            created_at=datetime(2026, 12, 27, tzinfo=UTC),
            updated_at=datetime(2026, 12, 27, tzinfo=UTC),
        )
        session.add(row)
        session.commit()
        rid = row.id
        submission.apply(
            session,
            world.holder,
            submission.TemplateUpdate(
                meta_id="777", name="thanks", language="en", status="approved"
            ),
            datetime(2026, 12, 28, tzinfo=UTC),
        )
        assert session.get(TemplateDraft, rid).added_version is None
    assert [p.kind for p in pulls(world)] == ["template_submission"]


def test_github_trouble_does_not_fail_meta_s_webhook(setup):
    """Review: Meta's decision is kept on the draft and the webhook doesn't fail when the
    templates.yaml PR can't be written; the draft says why."""
    world, github, _ = setup
    from wingman_leads.db.models import TemplateDraft

    with world.factory() as session:
        row = TemplateDraft(
            purpose="thank_you",
            draft={"name": "event_welcome", "language": "en", "category": "marketing"},
            meta_status="approved",
            meta_id="901100000000001",
            created_at=datetime(2026, 12, 27, tzinfo=UTC),
            updated_at=datetime(2026, 12, 27, tzinfo=UTC),
        )
        session.add(row)
        session.commit()
        rid = row.id
        github.fail_writes = 403
        submission.apply(
            session,
            world.holder,
            submission.TemplateUpdate(
                meta_id="901100000000001", name="event_welcome", language="en", status="paused"
            ),
            datetime(2026, 12, 28, tzinfo=UTC),
        )
        stored = session.get(TemplateDraft, rid)
        assert stored.meta_status == "paused"
        assert stored.error and "pull request" in stored.error


def _draft(world, **fields):
    from wingman_leads.db.models import TemplateDraft

    data = dict(
        purpose="thank_you",
        draft={"name": "thanks", "language": "en", "category": "utility", "body": "Thanks!"},
        meta_status="pending",
        meta_id="777",
        created_at=datetime(2026, 12, 27, tzinfo=UTC),
        updated_at=datetime(2026, 12, 27, tzinfo=UTC),
    )
    data.update(fields)
    with world.factory() as session:
        row = TemplateDraft(**data)
        session.add(row)
        session.commit()
        return row.id


def _apply(world, meta_id=None, **update):
    with world.factory() as session:
        submission.apply(
            session,
            world.holder,
            submission.TemplateUpdate(meta_id=meta_id, **update),
            datetime(2026, 12, 28, tzinfo=UTC),
        )


def test_a_read_github_cant_answer_is_not_taken_from_live(setup):
    """Codex P2: with the open PR unreadable, the live file isn't a stand-in for it: an update
    the live file already shows (but the PR undoes) is reported as not written."""
    world, github, _ = setup
    from wingman_leads.db.models import TemplateDraft

    _apply(world, name="event_welcome", language="en", status="paused")
    rid = _draft(
        world,
        draft={"name": "event_welcome", "language": "en", "category": "marketing", "body": "Hi"},
        meta_status="paused",
        meta_id="901100000000001",
    )
    github.fail_status = 500

    _apply(world, meta_id="901100000000001", name="event_welcome", language="en", status="approved")

    with world.factory() as session:
        assert session.get(TemplateDraft, rid).error
    github.fail_status = None
    assert world.client.post("/api/knowledge/templates/refresh", headers=AUTH).status_code == 200
    github.fail_status = 500
    r = world.client.post("/api/knowledge/templates/refresh", headers=AUTH)
    assert r.status_code == 502


def test_an_open_path_pr_takes_in_live_through_its_templates_pr(tmp_path):
    """Codex P2: with both setup PRs open, the templates PR is brought up to date with live
    before the path PR takes its head, so the path PR sees what went live."""
    folder = unlabelled_folder(tmp_path / "src")
    world, github, live = make(tmp_path, folder)
    try:
        pid = save_proposal(world, live)
        assert (
            world.client.post(f"/api/setup/proposals/{pid}/approve-all", headers=AUTH).status_code
            == 200
        )
        by_kind = {p.kind: p for p in pulls(world)}
        files = github.branch_files("master")
        faqs = files["faqs.yaml"] + b"\n# live\n"
        github.push("q" * 40, {**files, "faqs.yaml": faqs})
        world.holder.sync()

        path, opened = world.holder.read_change_file(
            "setup_path", "path.yaml", after="setup_templates"
        )
        result = world.holder.write_change(
            "setup_path",
            "path.yaml",
            path + b"\n# again\n",
            opened,
            "t",
            "why",
            after="setup_templates",
        )

        assert result.ok, result.errors
        assert github.branch_files(by_kind["setup_path"].branch)["faqs.yaml"] == faqs
        assert github.branch_files(by_kind["setup_templates"].branch)["faqs.yaml"] == faqs
    finally:
        world.engine.dispose()


def test_a_merged_submission_is_not_reapplied_over_the_owners_edits(setup):
    """Codex P2: once the approved submission is live, a later approval (Check with WhatsApp)
    records it and leaves the owner's edits alone, instead of opening a PR to undo them."""
    world, github, _ = setup
    from wingman_leads.db.models import TemplateDraft

    rid = _draft(world)
    _apply(world, meta_id="777", name="thanks", language="en", status="approved")
    github.merge(101)
    world.holder.sync()
    world.holder.drafts.follow()
    files = github.branch_files("master")
    templates = load_templates(files["templates.yaml"])
    from wingman_leads.knowledge.templates_refresh import to_yaml

    for t in templates:
        if t.name == "thanks":
            t.body = "Thank you so much!"
    github.push("e" * 40, {**files, "templates.yaml": to_yaml(templates)})
    world.holder.sync()

    _apply(world, meta_id="777", name="thanks", language="en", status="approved")

    assert len(github.pulls) == 1
    with world.factory() as session:
        assert session.get(TemplateDraft, rid).added_version is not None


def test_a_refreshs_bare_copy_doesnt_count_as_the_submission(tmp_path):
    """Review: a refresh puts an approved template live without the submission's purpose and
    sources; Meta's approval then still writes them, in a submission PR."""
    source = FakeSource(hello(name="thanks", category="utility", body="Thanks!", meta_id="777"))
    world, github, live = make(tmp_path, EVENTCO, source=source)
    try:
        from wingman_leads.db.models import TemplateDraft

        rid = _draft(world)
        assert (
            world.client.post("/api/knowledge/templates/refresh", headers=AUTH).status_code == 200
        )
        github.merge(max(github.pulls))
        world.holder.sync()
        world.holder.drafts.follow()

        _apply(world, meta_id="777", name="thanks", language="en", status="approved")

        [pull] = [p for p in pulls(world) if p.state == "open"]
        assert pull.kind == "template_submission"
        on_branch = {
            t.name: t for t in load_templates(github.branch_files(pull.branch)["templates.yaml"])
        }
        assert on_branch["thanks"].purpose == "thank_you"
        with world.factory() as session:
            assert session.get(TemplateDraft, rid).added_version is None
        github.merge(pull.number)
        world.holder.sync()
        world.holder.drafts.follow()
        _apply(world, meta_id="777", name="thanks", language="en", status="approved")
        with world.factory() as session:
            assert session.get(TemplateDraft, rid).added_version is not None
    finally:
        world.engine.dispose()


def test_a_repeated_approval_leaves_a_reviewers_fix_on_the_submission_pr(setup):
    """Review: the submitted template replaces the file's copy once per submission, not on
    every approved update while its PR is open."""
    from wingman_leads.knowledge.templates_refresh import to_yaml

    world, github, _ = setup
    _draft(world)
    _apply(world, meta_id="777", name="thanks", language="en", status="approved")
    branch = github.pulls[max(github.pulls)]["head"]
    files = github.branch_files(branch)
    templates = load_templates(files["templates.yaml"])
    for t in templates:
        if t.name == "thanks":
            t.body = "Thanks a lot!"
    github.push("r" * 40, {**files, "templates.yaml": to_yaml(templates)}, branch=branch)

    _apply(world, meta_id="777", name="thanks", language="en", status="approved")

    on_branch = {t.name: t for t in load_templates(github.branch_files(branch)["templates.yaml"])}
    assert on_branch["thanks"].body == "Thanks a lot!"


def test_a_newer_proposal_doesnt_overwrite_an_open_path_pr(tmp_path):
    """Review: a path approval whose proposal wasn't made on the open path PR's path.yaml is
    out of date, as with a folder, rather than replacing the PR's file."""
    folder = unlabelled_folder(tmp_path / "src")
    world, github, live = make(tmp_path, folder)
    try:
        pid = save_proposal(world, live)
        assert (
            world.client.post(f"/api/setup/proposals/{pid}/approve-all", headers=AUTH).status_code
            == 200
        )
        path_pr = {p.kind: p for p in pulls(world)}["setup_path"]
        files = github.branch_files(path_pr.branch)
        fixed = files["path.yaml"] + b"\n# reviewer fix\n"
        github.push("r" * 40, {**files, "path.yaml": fixed}, branch=path_pr.branch)
        newer = save_proposal(world, live)

        r = world.client.post(f"/api/setup/proposals/{newer}/items/path/approve", headers=AUTH)

        assert r.status_code == 409 and r.json()["error"]["code"] == "out_of_date"
        assert github.branch_files(path_pr.branch)["path.yaml"] == fixed
    finally:
        world.engine.dispose()


def test_github_trouble_with_no_draft_lets_meta_retry(setup):
    """Codex P2: an update for a template with no draft has nowhere to be kept, so GitHub
    trouble fails it (Meta's webhook is retried) instead of dropping it."""
    world, github, _ = setup
    github.fail_status = 500
    with pytest.raises(submission.TemplatesFileNotSaved):
        _apply(world, name="event_welcome", language="en", status="paused")
