"""Reading knowledge from a GitHub repo (BW-111), through GitHub's REST API only: no git binary
and no checkout. A fine-grained token for the one repo is all it needs.

Every failure is a ``GitHubError`` whose message is one plain line safe to log and show: it
names the repo and what GitHub said, never the token or a response body.
"""

import base64
import binascii
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import quote

import httpx

API_URL = "https://api.github.com"
# Short: a start and a Reload click wait on it.
TIMEOUT_SECONDS = 10.0
# Far above any knowledge file; a bigger one is refused rather than read.
MAX_FILE_BYTES = 1024 * 1024

REPO_PATTERN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def commit_url(repo: str, commit: str | None) -> str | None:
    """A commit's page on GitHub."""
    return f"https://github.com/{repo}/commit/{commit}" if commit else None


class GitHubError(Exception):
    """A GitHub call failed; the message is one safe, plain-language line."""


class GitHubAuthError(GitHubError):
    """401: the token is wrong, expired or revoked."""


class GitHubForbidden(GitHubError):
    """403: the token may not read (or write) this repo."""


class GitHubNotFound(GitHubError):
    """404: no such repo, branch, commit or folder, or the token can't see the repo."""


class GitHubRateLimited(GitHubError):
    """GitHub's rate limit for the token was reached."""


class GitHubUnreachable(GitHubError):
    """No answer: a timeout, a network failure or a GitHub server error. For a write, whether
    it happened is unknown."""


class GitHubRejected(GitHubError):
    """422: GitHub refused a write (a branch that already exists, a ref that can't move)."""


class GitHubConflict(GitHubRejected):
    """409: a merge GitHub was asked to make conflicts; nothing moved."""


@dataclass(frozen=True)
class Author:
    """Who knowledge commits made in Wingman are by (BW-113)."""

    name: str
    email: str


@dataclass(frozen=True)
class PullRequest:
    """A pull request as Wingman follows it (BW-115)."""

    number: int
    url: str
    state: str  # "open", "merged" or "closed" (closed without merging)
    head_commit: str | None
    merge_commit: str | None


class GitHubClient:
    """The calls Wingman makes for one repo."""

    def __init__(
        self,
        repo: str,
        token: str,
        *,
        client: httpx.Client | None = None,
        base_url: str = API_URL,
        timeout: float = TIMEOUT_SECONDS,
    ):
        self.repo = repo
        self._token = token
        # Redirects are not followed: one could take the token to another host.
        self._client = client or httpx.Client(follow_redirects=False)
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    def head(self, branch: str) -> str:
        """The sha of `branch`'s newest commit."""
        data = self._get(f"/git/ref/heads/{quote(branch, safe='/')}", f"branch {branch}")
        sha = _field(data, "object", "sha")
        if not isinstance(sha, str):
            raise GitHubError(f"GitHub: {self.repo} answered without a commit for {branch}")
        return sha

    def branch_head(self, branch: str) -> str | None:
        """The sha `branch` points at, or None if there is no such branch."""
        try:
            return self.head(branch)
        except GitHubNotFound:
            return None

    def commit_files(
        self,
        parent: str,
        folder: str,
        changes: Mapping[str, bytes | None],
        message: str,
        author: Author,
    ) -> str:
        """Make one commit on top of `parent` that sets each of `changes` in `folder` (None:
        delete it), through the Git Data API; returns its sha. No branch moves."""
        base_tree = _field(
            self._call("GET", f"/git/commits/{parent}", f"commit {parent[:7]}"), "tree", "sha"
        )
        entries = []
        for name, content in changes.items():
            path = f"{folder.strip('/')}/{name}" if folder.strip("/") else name
            if content is None:
                entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
                continue
            blob = self._call(
                "POST",
                "/git/blobs",
                name,
                {"content": base64.b64encode(content).decode(), "encoding": "base64"},
            )
            entries.append(
                {"path": path, "mode": "100644", "type": "blob", "sha": _sha(blob, self.repo)}
            )
        tree = self._call("POST", "/git/trees", "a tree", {"base_tree": base_tree, "tree": entries})
        commit = self._call(
            "POST",
            "/git/commits",
            "a commit",
            {
                "message": message,
                "tree": _sha(tree, self.repo),
                "parents": [parent],
                "author": {"name": author.name, "email": author.email},
            },
        )
        return _sha(commit, self.repo)

    def set_branch(self, branch: str, commit: str) -> None:
        """Point `branch` at `commit`, creating it if it doesn't exist. Forced: Wingman's own
        record of the branch is what counts, so a commit left by a write whose outcome was
        unknown is replaced."""
        ref = quote(branch, safe="/")
        try:
            self._call(
                "PATCH",
                f"/git/refs/heads/{ref}",
                f"branch {branch}",
                {"sha": commit, "force": True},
            )
        except (GitHubNotFound, GitHubRejected):
            # PATCH on a missing ref is 422 ("Reference does not exist") or 404: create it.
            self._call(
                "POST",
                "/git/refs",
                f"branch {branch}",
                {"ref": f"refs/heads/{branch}", "sha": commit},
            )

    def merge_into(self, branch: str, commit: str, message: str) -> str | None:
        """Merge `commit` into `branch` on GitHub (its merges API: a real git merge of the
        whole tree, made on the branch's current head, which then moves to it). Returns the
        merge commit, or None when `branch` already has `commit`. A conflict raises
        `GitHubConflict` and moves nothing."""
        data = self._call(
            "POST",
            "/merges",
            f"merging into {branch}",
            {"base": branch, "head": commit, "commit_message": message},
        )
        return _sha(data, self.repo) if data else None

    def advance_branch(self, branch: str, commit: str) -> None:
        """Move `branch` to `commit` only as a fast-forward, and only if it still exists: a
        branch someone else pushed to meanwhile, or one deleted after its PR merged, is left
        alone and GitHub answers 422 (`GitHubRejected`)."""
        self._call(
            "PATCH",
            f"/git/refs/heads/{quote(branch, safe='/')}",
            f"branch {branch}",
            {"sha": commit, "force": False},
        )

    def delete_branch(self, branch: str) -> None:
        """Delete `branch`; one already gone is fine. GitHub also answers 422 for refusals
        that leave the branch in place, so a 422 counts as gone only if the branch is."""
        try:
            self._call("DELETE", f"/git/refs/heads/{quote(branch, safe='/')}", f"branch {branch}")
        except GitHubNotFound:
            pass
        except GitHubRejected:
            if self.branch_head(branch) is not None:
                raise

    def create_pull(self, head: str, base: str, title: str, body: str) -> PullRequest:
        """Open a pull request from `head` into `base`. GitHub refuses (422) a second open one
        for the same head: then the open one is returned."""
        try:
            data = self._call(
                "POST",
                "/pulls",
                "a pull request",
                {"head": head, "base": base, "title": title, "body": body},
            )
        except GitHubRejected:
            found = self.find_pull(head, state="open")
            if found is None:
                raise
            return found
        return _pull(data, self.repo)

    def find_pull(self, head: str, state: str = "all") -> PullRequest | None:
        """The newest pull request from branch `head` of this repo, or None."""
        owner = self.repo.split("/")[0]
        query = f"head={quote(owner)}:{quote(head, safe='')}&state={state}&sort=created"
        data = self._call("GET", f"/pulls?{query}&direction=desc&per_page=5", "pull requests")
        if not isinstance(data, list) or not data:
            return None
        return _pull(data[0], self.repo)

    def get_pull(self, number: int) -> PullRequest:
        return _pull(self._get(f"/pulls/{int(number)}", f"pull request #{number}"), self.repo)

    def merge_base(self, base: str, head: str) -> str:
        """The newest commit both `base` and `head` descend from (GitHub's compare API)."""
        data = self._get(f"/compare/{quote(base)}...{quote(head)}", f"{base[:7]}...{head[:7]}")
        sha = _field(data, "merge_base_commit", "sha")
        if not isinstance(sha, str):
            raise GitHubError(f"GitHub: {self.repo} answered without a merge base")
        return sha

    def add_labels(self, number: int, labels: list[str]) -> None:
        if labels:
            self._call(
                "POST",
                f"/issues/{int(number)}/labels",
                f"labels on #{number}",
                {"labels": list(labels)},
            )

    def files_at(self, commit: str, folder: str, names: Iterable[str]) -> dict[str, bytes]:
        """The files called one of `names` directly in `folder` at `commit` (others are left
        out, and a name the commit doesn't have is simply absent)."""
        tree = _field(self._get(f"/git/commits/{commit}", f"commit {commit[:7]}"), "tree", "sha")
        for part in [p for p in folder.strip("/").split("/") if p]:
            entry = self._entry(tree, part, commit)
            if entry is None or entry.get("type") != "tree":
                raise GitHubNotFound(
                    f"GitHub: {self.repo} has no folder {folder} at commit {commit[:7]}"
                )
            tree = entry.get("sha")
        wanted = set(names)
        files: dict[str, bytes] = {}
        for entry in self._tree(tree, commit):
            name = entry.get("path")
            if name in wanted and entry.get("type") == "blob":
                files[name] = self._blob(entry.get("sha"), name)
        return files

    def _entry(self, tree: object, name: str, commit: str) -> dict | None:
        return next((e for e in self._tree(tree, commit) if e.get("path") == name), None)

    def _tree(self, sha: object, commit: str) -> list[dict]:
        if not isinstance(sha, str):
            raise GitHubError(f"GitHub: {self.repo} answered without a tree at {commit[:7]}")
        data = self._get(f"/git/trees/{sha}", f"commit {commit[:7]}")
        entries = data.get("tree") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise GitHubError(f"GitHub: {self.repo} answered without a tree at {commit[:7]}")
        return [e for e in entries if isinstance(e, dict)]

    def _blob(self, sha: object, name: str) -> bytes:
        if not isinstance(sha, str):
            raise GitHubError(f"GitHub: {self.repo} answered without the content of {name}")
        data = self._get(f"/git/blobs/{sha}", name)
        size = data.get("size") if isinstance(data, dict) else None
        if isinstance(size, int) and size > MAX_FILE_BYTES:
            raise GitHubError(f"GitHub: {name} is larger than {MAX_FILE_BYTES} bytes")
        if not isinstance(data, dict) or data.get("encoding") != "base64":
            raise GitHubError(f"GitHub: {self.repo} answered without the content of {name}")
        try:
            return base64.b64decode(str(data.get("content", "")), validate=False)
        except (binascii.Error, ValueError):
            raise GitHubError(f"GitHub: the content of {name} could not be read") from None

    def _get(self, path: str, what: str) -> dict:
        return self._call("GET", path, what)

    def _call(self, method: str, path: str, what: str, body: dict | None = None) -> dict:
        url = f"{self._base}/repos/{self.repo}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        try:
            response = self._client.request(
                method, url, headers=headers, json=body, timeout=self._timeout
            )
        except httpx.TimeoutException:
            raise GitHubUnreachable(f"GitHub: no answer within {self._timeout:g} seconds") from None
        except httpx.HTTPError as exc:
            raise GitHubUnreachable(
                f"GitHub: could not be reached ({type(exc).__name__})"
            ) from None
        status = response.status_code
        if status == 204:
            return {}
        if status in (200, 201):
            try:
                return response.json()
            except ValueError:
                raise GitHubError(f"GitHub: {self.repo} answered with something not JSON") from None
        raise _failure(self.repo, status, response.headers, what)


def _failure(repo: str, status: int, headers: httpx.Headers, what: str) -> GitHubError:
    if status in (403, 429) and (headers.get("x-ratelimit-remaining") == "0" or status == 429):
        return GitHubRateLimited("GitHub: the token's rate limit was reached; it will retry")
    if status == 401:
        return GitHubAuthError("GitHub: the token was refused (HTTP 401); check it is still valid")
    if status == 403:
        return GitHubForbidden(
            f"GitHub: the token may not use {repo} for {what} (HTTP 403); give it Contents "
            "access to it (read and write, to edit knowledge in Wingman)"
        )
    if status == 422:
        return GitHubRejected(f"GitHub: refused the change to {what} (HTTP 422)")
    if status == 409:
        return GitHubConflict(f"GitHub: {what} conflicts (HTTP 409)")
    if status == 404:
        return GitHubNotFound(
            f"GitHub: {repo} or its {what} was not found (HTTP 404), or the token can't see it"
        )
    if status >= 500:
        return GitHubUnreachable(f"GitHub: answered HTTP {status}; it will retry")
    return GitHubError(f"GitHub: answered HTTP {status} for {what}")


def _pull(data: object, repo: str) -> PullRequest:
    number, url = _field(data, "number"), _field(data, "html_url")
    if not isinstance(number, int) or not isinstance(url, str):
        raise GitHubError(f"GitHub: {repo} answered without a pull request")
    if _field(data, "merged") is True or _field(data, "merged_at"):
        state = "merged"
    else:
        state = "open" if _field(data, "state") == "open" else "closed"
    head = _field(data, "head", "sha")
    merge = _field(data, "merge_commit_sha") if state == "merged" else None
    return PullRequest(
        number=number,
        url=url,
        state=state,
        head_commit=head if isinstance(head, str) else None,
        merge_commit=merge if isinstance(merge, str) else None,
    )


def _sha(data: object, repo: str) -> str:
    sha = _field(data, "sha")
    if not isinstance(sha, str):
        raise GitHubError(f"GitHub: {repo} answered a write without an id")
    return sha


def _field(data: object, *keys: str) -> object:
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data
