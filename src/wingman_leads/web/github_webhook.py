"""GitHub's webhook for the knowledge repo (BW-112): `POST /webhooks/github`.

Answers only when a workspace has `KNOWLEDGE_REPO` and `KNOWLEDGE_WEBHOOK_SECRET` set (otherwise
404). It needs no session or API key: each delivery is checked against `X-Hub-Signature-256`, an
HMAC-SHA256 of the raw body keyed with the secret, before anything in it is read. A missing or
wrong signature is 401 and changes nothing.

Every workspace's repo delivers here (BW-122), each signing with its workspace's own secret. A
delivery is for the workspace whose repo it names, and only if that workspace's secret signed it:
one signed by another's is ignored, so no workspace can wake another's sync.

A push to the base branch of the repo is only a nudge: the route wakes the sync thread and
answers at once, well inside GitHub's 10 seconds. The files are always read from GitHub's API by
the sync, never taken from the body, and a burst of pushes runs one sync. `ping` answers 200.
A `pull_request` event is a nudge too: the sync thread checks Wingman's open pull requests
(BW-115), reading their state from GitHub's API, not the body. Anything else, or another repo or
branch, is 202 and ignored. The poll stays as the fallback.

Nothing here logs the body or the secret.
"""

import hashlib
import hmac
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse, Response

from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID

log = logging.getLogger(__name__)

router = APIRouter()

PATH = "/webhooks/github"
# GitHub caps payloads at 25 MB; a push nudge is far smaller, and only its ref and repo are read.
MAX_BODY_BYTES = 5 * 1024 * 1024
# What to tick in the repo's webhook settings.
EVENTS = ("Pushes", "Pull requests")
_SIGNATURE = re.compile(r"sha256=([0-9a-fA-F]{64})")


@dataclass(frozen=True)
class Delivery:
    """The last signed delivery, so the Knowledge page can show the webhook works."""

    at: datetime
    event: str


@dataclass(frozen=True)
class Source:
    """A workspace's knowledge repo, and the secret its webhook signs with."""

    workspace_id: int
    repo: str
    branch: str
    secret: str = field(repr=False)


@router.post(PATH)
async def receive(request: Request) -> Response:
    # Async only to read the raw body; the other workspaces' settings are read off the event loop.
    deps = request.app.state.deps
    sources = await run_in_threadpool(_sources, deps)
    if not sources:
        raise HTTPException(status_code=404)
    body = await _read_body(request)
    if body is None:
        log.warning("GitHub webhook refused: body over %d bytes", MAX_BODY_BYTES)
        return PlainTextResponse("Too large", status_code=413)
    signature = request.headers.get("X-Hub-Signature-256")
    signers = [s for s in sources if _signed(body, signature, s.secret)]
    if not signers:
        log.warning("GitHub webhook refused: missing or wrong signature")
        return PlainTextResponse("Unauthorized", status_code=401)

    event = request.headers.get("X-GitHub-Event", "")
    delivery = Delivery(at=datetime.now(UTC), event=event[:40])
    for signer in signers:
        if signer.workspace_id == DEFAULT_WORKSPACE_ID:
            request.app.state.github_delivery = delivery
        else:
            request.app.state.github_deliveries[signer.workspace_id] = delivery
    if event == "ping":
        return PlainTextResponse("pong")
    try:
        data = json.loads(body)
    except ValueError:
        log.warning("GitHub webhook: signed body is not JSON; ignored")
        return PlainTextResponse("Bad request", status_code=400)
    name = _repo_name(data)
    source = next((s for s in signers if s.repo.lower() == name), None)
    if source is None:
        return PlainTextResponse("Ignored: another repo", status_code=202)
    if event == "push":
        if data.get("ref") != f"refs/heads/{source.branch}":
            return PlainTextResponse("Ignored: another branch", status_code=202)
        _wake(request, source)
        log.info(
            "GitHub webhook: push to %s of workspace %d; syncing",
            source.branch,
            source.workspace_id,
        )
        return PlainTextResponse("Sync queued", status_code=202)
    if event == "pull_request":
        # A PR merged, closed or updated: the sync thread checks Wingman's open PRs (BW-115).
        _wake(request, source)
        log.info(
            "GitHub webhook: pull request %s of workspace %d; checking",
            str(data.get("action"))[:20],
            source.workspace_id,
        )
        return PlainTextResponse("Check queued", status_code=202)
    return PlainTextResponse("Ignored", status_code=202)


def last_delivery(app, workspace_id: int) -> Delivery | None:
    """The last delivery the workspace's secret signed since Wingman started."""
    if workspace_id == DEFAULT_WORKSPACE_ID:
        return app.state.github_delivery
    return app.state.github_deliveries.get(workspace_id)


def _sources(deps) -> list[Source]:
    """Every workspace that takes deliveries, read each time as settings can change (BW-120)."""
    found = []
    # The repo the running knowledge follows, which a change that didn't load leaves as it was.
    repo, secret = deps.holder.repo, deps.resolved.knowledge_webhook_secret
    if repo is not None and secret is not None:
        found.append(
            Source(DEFAULT_WORKSPACE_ID, repo.name, repo.branch, secret.get_secret_value())
        )
    with deps.session_factory() as session:
        others = deps.workspace_settings.others_repos(session)
    for workspace_id, ours in others:
        if ours.knowledge_repo_configured and ours.knowledge_webhook_secret is not None:
            found.append(
                Source(
                    workspace_id,
                    ours.knowledge_repo,
                    ours.knowledge_branch,
                    ours.knowledge_webhook_secret.get_secret_value(),
                )
            )
    return found


def _wake(request: Request, source: Source) -> None:
    if source.workspace_id != DEFAULT_WORKSPACE_ID:
        request.app.state.deps.holders.sync_soon(source.workspace_id)
        return
    syncer = getattr(request.app.state, "knowledge_syncer", None)
    if syncer is not None:
        syncer.wake()


def _repo_name(data: object) -> str | None:
    repository = data.get("repository") if isinstance(data, dict) else None
    name = repository.get("full_name") if isinstance(repository, dict) else None
    return name.lower() if isinstance(name, str) else None


async def _read_body(request: Request) -> bytes | None:
    """The raw body, or None once it passes MAX_BODY_BYTES (without reading the rest)."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _signed(body: bytes, header: str | None, secret: str) -> bool:
    match = _SIGNATURE.fullmatch(header or "")
    if match is None:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, match.group(1).lower())
