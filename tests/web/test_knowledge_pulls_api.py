"""`GET /api/knowledge/pulls`: the knowledge pull requests Wingman opened, as stored (BW-133),
for a business's own system to list beside its knowledge editor."""

import shutil
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from github_fake import REPO, TOKEN, GitHub
from test_wingman_changes import files_of
from world import EVENTCO, World

from wingman_leads.db.models import KnowledgePull
from wingman_leads.knowledge.github import GitHubClient
from wingman_leads.knowledge.holder import KnowledgeHolder, KnowledgeRepo

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
AT = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)


class Counting:
    """The fake GitHub, counting the requests it gets."""

    def __init__(self, github: GitHub):
        self.github = github
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(f"{request.method} {request.url.path}")
        return self.github(request)


@pytest.fixture
def repo_world(tmp_path):
    counting = Counting(GitHub(files_of(EVENTCO)))
    live = tmp_path / "live"
    shutil.copytree(EVENTCO, live)
    client = GitHubClient(REPO, TOKEN, client=httpx.Client(transport=httpx.MockTransport(counting)))
    w = World(tmp_path, holder=KnowledgeHolder(live, repo=KnowledgeRepo(client)), api_key=KEY)
    w.github = counting
    yield w
    w.engine.dispose()


def add_pull(world, kind, state="open", number=None, minutes=0, **fields) -> None:
    with world.factory() as session:
        session.add(
            KnowledgePull(
                kind=kind,
                branch=fields.pop("branch", f"wingman/{kind}-{minutes}"),
                title=fields.pop("title", f"A {kind} change"),
                number=number,
                url=f"https://github.com/{REPO}/pull/{number}" if number else None,
                state=state,
                created_at=AT + timedelta(minutes=minutes),
                updated_at=AT + timedelta(minutes=minutes + 1),
                **fields,
            )
        )
        session.commit()


def listed(world, **params):
    response = world.client.get("/api/knowledge/pulls", params=params or None, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def test_lists_the_open_pulls_newest_first_with_their_kind(repo_world):
    add_pull(repo_world, "draft", number=4, minutes=0, title="Knowledge: faqs.yaml")
    add_pull(repo_world, "templates_refresh", number=7, minutes=5)

    body = listed(repo_world)

    assert body["repo"] == REPO
    assert [(p["number"], p["kind"]) for p in body["pulls"]] == [
        (7, "templates_refresh"),
        (4, "draft"),
    ]
    newest = body["pulls"][0]
    assert newest["url"] == f"https://github.com/{REPO}/pull/7"
    assert newest["state"] == "open"
    assert newest["branch"] == "wingman/templates_refresh-5"
    assert newest["title"] == "A templates_refresh change"
    assert newest["created_at"].startswith("2026-12-20T09:05:00")
    assert newest["updated_at"].startswith("2026-12-20T09:06:00")


def test_a_pull_still_being_opened_is_listed_without_a_number(repo_world):
    add_pull(repo_world, "setup_path", state="opening")

    [pull] = listed(repo_world)["pulls"]

    assert (pull["state"], pull["number"], pull["url"]) == ("opening", None, None)


def test_merged_and_closed_ones_only_with_state_all(repo_world):
    add_pull(repo_world, "draft", state="merged", number=2, minutes=0, merge_commit="b" * 40)
    add_pull(repo_world, "setup_templates", state="closed", number=3, minutes=1)
    add_pull(repo_world, "templates_refresh", number=5, minutes=2)

    assert [p["number"] for p in listed(repo_world)["pulls"]] == [5]
    every = listed(repo_world, state="all")["pulls"]
    assert [(p["number"], p["state"]) for p in every] == [(5, "open"), (3, "closed"), (2, "merged")]
    assert every[2]["merge_commit"] == "b" * 40


def test_an_unknown_state_is_422(repo_world):
    response = repo_world.client.get("/api/knowledge/pulls?state=merged", headers=AUTH)

    assert response.status_code == 422


def test_listing_asks_github_nothing(repo_world):
    add_pull(repo_world, "draft", number=4)
    before = list(repo_world.github.requests)

    listed(repo_world)
    listed(repo_world, state="all")

    assert repo_world.github.requests == before


def test_without_a_repo_the_list_is_empty(tmp_path):
    w = World(tmp_path, api_key=KEY)
    try:
        assert listed(w) == {"repo": None, "pulls": []}
    finally:
        w.engine.dispose()


def test_the_list_needs_the_key(repo_world):
    response = repo_world.client.get("/api/knowledge/pulls")

    assert response.status_code == 401


def test_openapi_documents_the_list(repo_world):
    document = repo_world.client.get("/api/openapi.json", headers=AUTH).json()
    operation = document["paths"]["/api/knowledge/pulls"]["get"]
    assert "example" in operation["responses"]["200"]["content"]["application/json"]
