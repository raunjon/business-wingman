"""The GitHub client (BW-111): the branch head and the knowledge files at a commit, through the
REST API, with typed errors that never carry the token. Never touches the network."""

import base64

import httpx
import pytest

from wingman_leads.knowledge.github import (
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    GitHubForbidden,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubUnreachable,
)

TOKEN = "github_pat_SECRET_do_not_show_0123456789"
REPO = "acme/knowledge"


class FakeGitHub:
    """A tiny GitHub: one branch whose head commit holds `files` under `folder`."""

    def __init__(self, files: dict[str, bytes], folder: str = "knowledge", head: str = "c" * 40):
        self.head = head
        self.requests: list[httpx.Request] = []
        self.blobs = {f"blob-{n}": content for n, content in files.items()}
        file_entries = [{"path": n, "type": "blob", "sha": f"blob-{n}"} for n in files] + [
            {"path": "README.md", "type": "blob", "sha": "blob-readme"}
        ]
        self.blobs["blob-readme"] = b"not knowledge"
        self.trees = {"tree-folder": file_entries}
        # The folder may be nested ("a/b"): a tree per level, the last holding the files.
        parts = [p for p in folder.split("/") if p]
        child = "tree-folder"
        for i in reversed(range(len(parts))):
            sha = f"tree-{i}" if i else "tree-root"
            self.trees[sha] = [{"path": parts[i], "type": "tree", "sha": child}]
            child = sha
        if not parts:
            self.trees["tree-root"] = file_entries
        self.root = "tree-root"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix(f"/repos/{REPO}")
        if path == "/git/ref/heads/master":
            return httpx.Response(200, json={"object": {"sha": self.head, "type": "commit"}})
        if path == f"/git/commits/{self.head}":
            return httpx.Response(200, json={"sha": self.head, "tree": {"sha": self.root}})
        if path.startswith("/git/trees/") and path.removeprefix("/git/trees/") in self.trees:
            return httpx.Response(200, json={"tree": self.trees[path.removeprefix("/git/trees/")]})
        if path.startswith("/git/blobs/"):
            content = self.blobs[path.removeprefix("/git/blobs/")]
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "size": len(content),
                    "content": base64.encodebytes(content).decode(),
                },
            )
        return httpx.Response(404, json={"message": "Not Found"})


def client_for(handler) -> GitHubClient:
    return GitHubClient(REPO, TOKEN, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_reads_the_head_and_only_the_knowledge_files_at_it():
    gh = FakeGitHub({"faqs.yaml": b"- id: a\n", "business.md": b"# Hi\n"})
    client = client_for(gh)

    head = client.head("master")
    files = client.files_at(head, "knowledge", ["faqs.yaml", "business.md", "rules.yaml"])

    assert head == gh.head
    assert files == {"faqs.yaml": b"- id: a\n", "business.md": b"# Hi\n"}
    # Every call carries the token as a bearer token, and only to GitHub's API.
    assert all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in gh.requests)
    assert {r.url.host for r in gh.requests} == {"api.github.com"}
    # README.md isn't a knowledge file, so its content was never fetched.
    assert not any(r.url.path.endswith("blob-readme") for r in gh.requests)


@pytest.mark.parametrize("folder", ["deep/er/knowledge", ""])
def test_a_nested_folder_or_the_repo_root(folder):
    gh = FakeGitHub({"faqs.yaml": b"x"}, folder=folder)
    client = client_for(gh)
    assert client.files_at(client.head("master"), folder, ["faqs.yaml"]) == {"faqs.yaml": b"x"}


def test_a_missing_folder_is_not_found():
    gh = FakeGitHub({"faqs.yaml": b"x"}, folder="knowledge")
    client = client_for(gh)
    with pytest.raises(GitHubNotFound, match="no folder elsewhere"):
        client.files_at(client.head("master"), "elsewhere", ["faqs.yaml"])


@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (401, {}, GitHubAuthError),
        (403, {}, GitHubForbidden),
        (403, {"x-ratelimit-remaining": "0"}, GitHubRateLimited),
        (429, {}, GitHubRateLimited),
        (404, {}, GitHubNotFound),
        (502, {}, GitHubUnreachable),
        (418, {}, GitHubError),
    ],
)
def test_each_refusal_is_typed_and_never_names_the_token(status, headers, error):
    def handler(request):
        return httpx.Response(status, headers=headers, json={"message": f"echo {TOKEN}"})

    with pytest.raises(error) as caught:
        client_for(handler).head("master")
    assert TOKEN not in str(caught.value)
    assert "echo" not in str(caught.value)  # the body is never quoted


def test_a_timeout_and_a_network_failure_are_unreachable():
    def timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    def down(request):
        raise httpx.ConnectError(f"no route {TOKEN}", request=request)

    with pytest.raises(GitHubUnreachable, match="no answer within"):
        client_for(timeout).head("master")
    with pytest.raises(GitHubUnreachable) as caught:
        client_for(down).head("master")
    assert TOKEN not in str(caught.value)


def test_redirects_are_not_followed():
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(302, headers={"location": "https://evil.example.com/"})

    with pytest.raises(GitHubError):
        GitHubClient(REPO, TOKEN, client=httpx.Client(transport=httpx.MockTransport(handler))).head(
            "master"
        )
    assert calls == ["api.github.com"]


class Writes:
    """Answers the write calls with fixed ids and records each request's method, path, body."""

    def __init__(self, patch_status: int = 200, delete_status: int = 204):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.patch_status = patch_status
        self.delete_status = delete_status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import json

        path = request.url.path.removeprefix(f"/repos/{REPO}")
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        if request.method == "GET" and path.startswith("/git/commits/"):
            return httpx.Response(200, json={"tree": {"sha": "base-tree"}})
        if request.method == "GET" and path == "/git/ref/heads/wingman/draft":
            return httpx.Response(404)
        if path == "/git/blobs":
            return httpx.Response(201, json={"sha": f"blob{len(self.calls)}"})
        if path == "/git/trees":
            return httpx.Response(201, json={"sha": "new-tree"})
        if path == "/git/commits":
            return httpx.Response(201, json={"sha": "new-commit"})
        if request.method == "PATCH":
            return httpx.Response(self.patch_status, json={"object": {"sha": "x"}})
        if request.method == "POST" and path == "/git/refs":
            return httpx.Response(201, json={"ref": "x"})
        if request.method == "DELETE":
            return httpx.Response(self.delete_status)
        return httpx.Response(500)


def writer(fake) -> GitHubClient:
    return GitHubClient(REPO, TOKEN, client=httpx.Client(transport=httpx.MockTransport(fake)))


def test_commit_files_makes_one_commit_on_the_parent_without_moving_a_branch():
    from wingman_leads.knowledge.github import Author

    fake = Writes()
    sha = writer(fake).commit_files(
        "p" * 40, "knowledge", {"faqs.yaml": b"new", "rules.yaml": None}, "msg", Author("W", "w@x")
    )

    assert sha == "new-commit"
    blob = next(c for c in fake.calls if c[1] == "/git/blobs")
    assert base64.b64decode(blob[2]["content"]) == b"new"
    tree = next(c for c in fake.calls if c[1] == "/git/trees")[2]
    assert tree["base_tree"] == "base-tree"
    assert {e["path"]: e["sha"] for e in tree["tree"]} == {
        "knowledge/faqs.yaml": f"blob{fake.calls.index(blob) + 1}",
        "knowledge/rules.yaml": None,
    }
    commit = next(c for c in fake.calls if c[1] == "/git/commits" and c[0] == "POST")[2]
    assert commit["parents"] == ["p" * 40] and commit["tree"] == "new-tree"
    assert commit["author"] == {"name": "W", "email": "w@x"}
    assert not any("/refs" in c[1] for c in fake.calls)


def test_set_branch_forces_and_creates_a_missing_branch_and_delete_ignores_a_gone_one():
    fake = Writes(patch_status=422, delete_status=422)
    client = writer(fake)

    assert client.branch_head("wingman/draft") is None
    client.set_branch("wingman/draft", "c" * 40)
    client.delete_branch("wingman/draft")

    patch = next(c for c in fake.calls if c[0] == "PATCH")
    assert patch[1] == "/git/refs/heads/wingman/draft"
    assert patch[2] == {"sha": "c" * 40, "force": True}
    create = next(c for c in fake.calls if c[0] == "POST" and c[1] == "/git/refs")
    assert create[2] == {"ref": "refs/heads/wingman/draft", "sha": "c" * 40}
    assert ("DELETE", "/git/refs/heads/wingman/draft", None) in fake.calls


def test_a_refused_write_names_no_token():
    def refuse(request):
        return httpx.Response(403, json={"message": f"no {TOKEN}"})

    with pytest.raises(GitHubForbidden) as caught:
        writer(refuse).set_branch("wingman/draft", "c" * 40)
    assert TOKEN not in str(caught.value)


def test_a_refused_delete_of_a_branch_that_still_exists_is_raised():
    from wingman_leads.knowledge.github import GitHubRejected

    def github(request):
        path = request.url.path.removeprefix(f"/repos/{REPO}")
        if request.method == "DELETE":
            return httpx.Response(422, json={"message": "Validation failed"})
        if path == "/git/ref/heads/wingman/draft":
            return httpx.Response(200, json={"object": {"sha": "c" * 40}})
        return httpx.Response(500)

    with pytest.raises(GitHubRejected):
        writer(github).delete_branch("wingman/draft")
