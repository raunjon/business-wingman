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
    def __init__(self, files: dict[str, bytes]):
        self.commits: dict[str, dict[str, bytes]] = {}
        self.parents: dict[str, str | None] = {}
        self.refs: dict[str, str] = {}
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, tuple[str, list[dict]]] = {}
        self.messages: dict[str, tuple[str, dict]] = {}
        self.writes: list[tuple[str, str]] = []
        # Every request fails with this status; or only writes do; or writes time out.
        self.fail_status: int | None = None
        self.fail_writes: int | None = None
        self.timeout_writes = False
        self._ids = itertools.count(1)
        self.push("a" * 40, files)

    @property
    def head(self) -> str:
        return self.refs["master"]

    def push(self, sha: str, files: dict[str, bytes], branch: str = "master") -> None:
        self.parents[sha] = self.refs.get(branch)
        self.commits[sha] = dict(files)
        self.refs[branch] = sha

    def branch_files(self, branch: str) -> dict[str, bytes]:
        return self.commits[self.refs[branch]]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if self.fail_status is not None:
            return httpx.Response(self.fail_status, json={"message": "Bad credentials"})
        path = request.url.path.removeprefix(f"/repos/{REPO}")
        if request.method != "GET":
            self.writes.append((request.method, path))
            if self.timeout_writes:
                raise httpx.ReadTimeout("no answer", request=request)
            if self.fail_writes is not None:
                return httpx.Response(self.fail_writes, json={"message": "Refused"})
            return self._write(request, path)
        return self._read(path)

    def _read(self, path: str) -> httpx.Response:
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
            assert body["parents"] == [base], "a commit's tree is built on its parent"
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
            self.messages[sha] = (body["message"], body["author"])
            return httpx.Response(201, json={"sha": sha})
        if request.method == "PATCH" and path.startswith("/git/refs/heads/"):
            branch = path.removeprefix("/git/refs/heads/")
            if branch not in self.refs:
                return httpx.Response(422, json={"message": "Reference does not exist"})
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
            return httpx.Response(204)
        return httpx.Response(404)
