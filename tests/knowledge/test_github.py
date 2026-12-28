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
