"""Reading knowledge from a GitHub repo (BW-111), through GitHub's REST API only: no git binary
and no checkout. A fine-grained token for the one repo is all it needs.

Every failure is a ``GitHubError`` whose message is one plain line safe to log and show: it
names the repo and what GitHub said, never the token or a response body.
"""

import base64
import binascii
import re
from collections.abc import Iterable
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
    """No answer: a timeout, a network failure or a GitHub server error."""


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
        url = f"{self._base}/repos/{self.repo}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        try:
            response = self._client.get(url, headers=headers, timeout=self._timeout)
        except httpx.TimeoutException:
            raise GitHubUnreachable(f"GitHub: no answer within {self._timeout:g} seconds") from None
        except httpx.HTTPError as exc:
            raise GitHubUnreachable(
                f"GitHub: could not be reached ({type(exc).__name__})"
            ) from None
        status = response.status_code
        if status == 200:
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
            f"GitHub: the token may not read {repo} (HTTP 403); give it Contents access to it"
        )
    if status == 404:
        return GitHubNotFound(
            f"GitHub: {repo} or its {what} was not found (HTTP 404), or the token can't see it"
        )
    if status >= 500:
        return GitHubUnreachable(f"GitHub: answered HTTP {status}; it will retry")
    return GitHubError(f"GitHub: answered HTTP {status} for {what}")


def _field(data: object, *keys: str) -> object:
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data
