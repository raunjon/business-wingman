"""GitHub's REST API for one repo, in memory, for the knowledge-repo web tests (BW-111, BW-113).

Each commit holds the files of the `knowledge/` folder. Reads walk the commit's tree as the real
API does; writes (blobs, a tree on `base_tree`, a commit, refs) make real new commits, so a
draft branch can be read back and compared.
"""

import base64
import itertools

import httpx

TOKEN = "github_pat_SECRET_TOKEN_0123456789abcdef"
REPO = "acme/knowledge"
FOLDER = "knowledge/"


class GitHub:
    def __init__(self, files: dict[str, bytes], repo: str = REPO, token: str = TOKEN):
        self.repo, self.token = repo, token
        self.commits: dict[str, dict[str, bytes]] = {}
        self.parents: dict[str, str | None] = {}
        # A merge commit's second parent (Wingman catching its PR branch up with the base).
        self.second_parents: dict[str, str] = {}
        self.refs: dict[str, str] = {}
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, tuple[str, list[dict]]] = {}
        self.messages: dict[str, tuple[str, dict]] = {}
        self.writes: list[tuple[str, str]] = []
        # Every request fails with this status; or only writes do; or writes time out.
        self.fail_status: int | None = None
        self.fail_writes: int | None = None
        self.timeout_writes = False
        # Pull requests by number: head branch, base, title, body, state, labels, merge commit.
        self.pulls: dict[int, dict] = {}
        # The next PR create times out after GitHub made it (the outcome is unknown).
        self.timeout_after_pull = False
        self._ids = itertools.count(1)
        self.push("a" * 40, files)

    @property
    def head(self) -> str:
        return self.refs["master"]

    def push(self, sha: str, files: dict[str, bytes], branch: str = "master") -> None:
        self.parents[sha] = self.refs.get(branch)
        self.commits[sha] = dict(files)
        self.refs[branch] = sha

    def merge(self, number: int, *, delete_branch: bool = False) -> str:
        """Merge PR `number` as GitHub's merge button would: a new commit on the base with the
        head branch's files."""
        pull = self.pulls[number]
        sha = f"m{next(self._ids):039d}"
        self.push(sha, self.branch_files(pull["head"]), branch=pull["base"])
        pull.update(
            state="closed",
            merged=True,
            merge_commit_sha=sha,
            head_sha=self.refs[pull["head"]],
        )
        if delete_branch:
            self.refs.pop(pull["head"], None)
        return sha

    def close(self, number: int) -> None:
        self.pulls[number]["state"] = "closed"

    def _pull_json(self, number: int) -> dict:
        pull = self.pulls[number]
        head = pull.get("head_sha") or self.refs.get(pull["head"])
        return {
            "number": number,
            "html_url": f"https://github.com/{self.repo}/pull/{number}",
            "state": pull["state"],
            "merged": pull.get("merged", False),
            "merged_at": pull.get("merged_at"),
            "merge_commit_sha": pull.get("merge_commit_sha"),
            "head": {"ref": pull["head"], "sha": head},
        }

    def _pulls(self, request: httpx.Request, path: str) -> httpx.Response | None:
        import json

        if request.method == "POST" and path == "/pulls":
            body = json.loads(request.content)
            if any(p["head"] == body["head"] and p["state"] == "open" for p in self.pulls.values()):
                return httpx.Response(422, json={"message": "A pull request already exists"})
            number = 100 + len(self.pulls) + 1
            self.pulls[number] = {**body, "state": "open", "labels": []}
            if self.timeout_after_pull:
                self.timeout_after_pull = False
                raise httpx.ReadTimeout("no answer", request=request)
            return httpx.Response(201, json=self._pull_json(number))
        if request.method == "GET" and path == "/pulls":
            head = request.url.params["head"].split(":", 1)[1]
            state = request.url.params.get("state", "open")
            found = [
                self._pull_json(n)
                for n in sorted(self.pulls, reverse=True)
                if self.pulls[n]["head"] == head and state in ("all", self.pulls[n]["state"])
            ]
            return httpx.Response(200, json=found)
        if request.method == "GET" and path.startswith("/pulls/"):
            number = int(path.removeprefix("/pulls/"))
            if number not in self.pulls:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=self._pull_json(number))
        if request.method == "POST" and path.startswith("/issues/") and path.endswith("/labels"):
            number = int(path.split("/")[2])
            self.pulls[number]["labels"] += json.loads(request.content)["labels"]
            return httpx.Response(200, json=[])
        return None

    def branch_files(self, branch: str) -> dict[str, bytes]:
        return self.commits[self.refs[branch]]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {self.token}"
        if self.fail_status is not None:
            return httpx.Response(self.fail_status, json={"message": "Bad credentials"})
        path = request.url.path.removeprefix(f"/repos/{self.repo}")
        if path.startswith(("/pulls", "/issues/")):
            if request.method != "GET":
                self.writes.append((request.method, path))
                if self.timeout_writes:
                    raise httpx.ReadTimeout("no answer", request=request)
                if self.fail_writes is not None:
                    return httpx.Response(self.fail_writes, json={"message": "Refused"})
            return self._pulls(request, path) or httpx.Response(404)
        if request.method != "GET":
            self.writes.append((request.method, path))
            if self.timeout_writes:
                raise httpx.ReadTimeout("no answer", request=request)
            if self.fail_writes is not None:
                return httpx.Response(self.fail_writes, json={"message": "Refused"})
            return self._write(request, path)
        return self._read(path)

    def _merge_into(self, branch: str, commit: str) -> httpx.Response:
        """GitHub's merges API: a three-way merge of `commit` into `branch`, file by file and
        line by line (git merge-file), as a merge commit; 409 on a conflict."""
        ours = self.refs.get(branch)
        if ours is None:
            return httpx.Response(404)
        if commit in self._ancestors(ours):
            return httpx.Response(204)
        of_ours = set(self._ancestors(ours))
        parted = next(c for c in self._ancestors(commit) if c in of_ours)
        was, mine, theirs = self.commits[parted], self.commits[ours], self.commits[commit]
        files = {}
        for name in sorted({*was, *mine, *theirs}):
            a, o, t = was.get(name), mine.get(name), theirs.get(name)
            if o == a:
                pick = t
            elif t in (a, o):
                pick = o
            else:
                pick = _merge_file(a or b"", o or b"", t or b"")
                if pick is None:
                    return httpx.Response(409, json={"message": "Merge conflict"})
            if pick is not None:
                files[name] = pick
        sha = f"g{next(self._ids):039d}"
        self.commits[sha] = files
        self.parents[sha] = ours
        self.second_parents[sha] = commit
        self.refs[branch] = sha
        return httpx.Response(201, json={"sha": sha})

    def _ancestors(self, sha: str | None) -> list[str]:
        """`sha` and every commit it descends from, nearest first (both parents of a merge)."""
        out, queue = [], [sha] if sha is not None else []
        while queue:
            sha = queue.pop(0)
            if sha in out:
                continue
            out.append(sha)
            queue += [p for p in (self.parents.get(sha), self.second_parents.get(sha)) if p]
        return out

    def _read(self, path: str) -> httpx.Response:
        if path.startswith("/compare/"):
            base, head = path.removeprefix("/compare/").split("...")
            of_head = set(self._ancestors(head))
            shared = next((c for c in self._ancestors(base) if c in of_head), None)
            return httpx.Response(200, json={"merge_base_commit": {"sha": shared}})
        if path.startswith("/git/ref/heads/"):
            sha = self.refs.get(path.removeprefix("/git/ref/heads/"))
            if sha is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"object": {"sha": sha}})
        if path.startswith("/git/commits/"):
            sha = path.removeprefix("/git/commits/")
            if sha not in self.commits:
                return httpx.Response(404)
            return httpx.Response(200, json={"tree": {"sha": f"root-{sha}"}})
        if path.startswith("/git/trees/root-"):
            sha = path.removeprefix("/git/trees/root-")
            return httpx.Response(
                200, json={"tree": [{"path": "knowledge", "type": "tree", "sha": f"k-{sha}"}]}
            )
        if path.startswith("/git/trees/k-"):
            sha = path.removeprefix("/git/trees/k-")
            entries = [{"path": n, "type": "blob", "sha": f"{sha}:{n}"} for n in self.commits[sha]]
            return httpx.Response(200, json={"tree": entries})
        if path.startswith("/git/blobs/"):
            sha, name = path.removeprefix("/git/blobs/").split(":")
            content = self.commits[sha][name]
            return httpx.Response(
                200, json={"encoding": "base64", "content": base64.b64encode(content).decode()}
            )
        return httpx.Response(404)

    def _write(self, request: httpx.Request, path: str) -> httpx.Response:
        import json

        body = json.loads(request.content) if request.content else {}
        if request.method == "POST" and path == "/git/blobs":
            blob = f"blob{next(self._ids)}"
            self.blobs[blob] = base64.b64decode(body["content"])
            return httpx.Response(201, json={"sha": blob})
        if request.method == "POST" and path == "/git/trees":
            tree = f"tree{next(self._ids)}"
            base = body["base_tree"].removeprefix("root-")
            self.trees[tree] = (base, body["tree"])
            return httpx.Response(201, json={"sha": tree})
        if request.method == "POST" and path == "/git/commits":
            base, entries = self.trees[body["tree"]]
            assert body["parents"][0] == base, "a commit's tree is built on its first parent"
            files = dict(self.commits[base])
            for entry in entries:
                assert entry["path"].startswith(FOLDER)
                name = entry["path"].removeprefix(FOLDER)
                if entry["sha"] is None:
                    files.pop(name, None)
                else:
                    files[name] = self.blobs[entry["sha"]]
            sha = f"{next(self._ids):040d}"
            self.commits[sha] = files
            self.parents[sha] = base
            if len(body["parents"]) > 1:
                self.second_parents[sha] = body["parents"][1]
            self.messages[sha] = (body["message"], body["author"])
            return httpx.Response(201, json={"sha": sha})
        if request.method == "POST" and path == "/merges":
            return self._merge_into(body["base"], body["head"])
        if request.method == "PATCH" and path.startswith("/git/refs/heads/"):
            branch = path.removeprefix("/git/refs/heads/")
            if branch not in self.refs:
                return httpx.Response(422, json={"message": "Reference does not exist"})
            if not body.get("force") and self.refs[branch] not in self._ancestors(body["sha"]):
                return httpx.Response(422, json={"message": "Update is not a fast forward"})
            self.refs[branch] = body["sha"]
            return httpx.Response(200, json={"object": {"sha": body["sha"]}})
        if request.method == "POST" and path == "/git/refs":
            branch = body["ref"].removeprefix("refs/heads/")
            if branch in self.refs:
                return httpx.Response(422, json={"message": "Reference already exists"})
            self.refs[branch] = body["sha"]
            return httpx.Response(201, json={"object": {"sha": body["sha"]}})
        if request.method == "DELETE" and path.startswith("/git/refs/heads/"):
            branch = path.removeprefix("/git/refs/heads/")
            if self.refs.pop(branch, None) is None:
                return httpx.Response(422, json={"message": "Reference does not exist"})
            # As GitHub does: an open PR whose head branch is deleted is closed.
            for pull in self.pulls.values():
                if pull["head"] == branch and pull["state"] == "open":
                    pull["state"] = "closed"
            return httpx.Response(204)
        return httpx.Response(404)


def _merge_file(base: bytes, ours: bytes, theirs: bytes) -> bytes | None:
    """git's own line-by-line three-way merge of one file; None on a conflict."""
    import subprocess
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as folder:
        paths = []
        for label, content in (("ours", ours), ("base", base), ("theirs", theirs)):
            path = Path(folder) / label
            path.write_bytes(content)
            paths.append(str(path))
        done = subprocess.run(["git", "merge-file", "-p", *paths], capture_output=True)
    return done.stdout if done.returncode == 0 else None
