"""GitHub's webhook for the knowledge repo (BW-112): `POST /webhooks/github`.

Answers only with `KNOWLEDGE_REPO` and `KNOWLEDGE_WEBHOOK_SECRET` set (otherwise 404). It needs
no session or API key: each delivery is checked against `X-Hub-Signature-256`, an HMAC-SHA256 of
the raw body keyed with the secret, before anything in it is read. A missing or wrong signature
is 401 and changes nothing.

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
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response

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


@router.post(PATH)
async def receive(request: Request) -> Response:
    # Async only to read the raw body; nothing here touches the database or the network.
    deps = request.app.state.deps
    # The repo the running knowledge follows, and the secret as it is set now (BW-120).
    repo, webhook_secret = deps.holder.repo, deps.resolved.knowledge_webhook_secret
    if repo is None or webhook_secret is None:
        raise HTTPException(status_code=404)
    body = await _read_body(request)
    if body is None:
        log.warning("GitHub webhook refused: body over %d bytes", MAX_BODY_BYTES)
        return PlainTextResponse("Too large", status_code=413)
    secret = webhook_secret.get_secret_value()
    if not _signed(body, request.headers.get("X-Hub-Signature-256"), secret):
        log.warning("GitHub webhook refused: missing or wrong signature")
        return PlainTextResponse("Unauthorized", status_code=401)

    event = request.headers.get("X-GitHub-Event", "")
    request.app.state.github_delivery = Delivery(at=datetime.now(UTC), event=event[:40])
    if event == "ping":
        return PlainTextResponse("pong")
    try:
        data = json.loads(body)
    except ValueError:
        log.warning("GitHub webhook: signed body is not JSON; ignored")
        return PlainTextResponse("Bad request", status_code=400)
    if not isinstance(data, dict) or not _our_repo(data, repo.name):
        return PlainTextResponse("Ignored: another repo", status_code=202)
    if event == "push":
        if data.get("ref") != f"refs/heads/{repo.branch}":
            return PlainTextResponse("Ignored: another branch", status_code=202)
        syncer = getattr(request.app.state, "knowledge_syncer", None)
        if syncer is not None:
            syncer.wake()
        log.info("GitHub webhook: push to %s; syncing", repo.branch)
        return PlainTextResponse("Sync queued", status_code=202)
    if event == "pull_request":
        # A PR merged, closed or updated: the sync thread checks Wingman's open PRs (BW-115).
        syncer = getattr(request.app.state, "knowledge_syncer", None)
        if syncer is not None:
            syncer.wake()
        log.info("GitHub webhook: pull request %s; checking", str(data.get("action"))[:20])
        return PlainTextResponse("Check queued", status_code=202)
    return PlainTextResponse("Ignored", status_code=202)


def _our_repo(data: dict, repo: str) -> bool:
    repository = data.get("repository")
    name = repository.get("full_name") if isinstance(repository, dict) else None
    return isinstance(name, str) and name.lower() == repo.lower()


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
