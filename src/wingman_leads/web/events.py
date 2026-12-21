"""`/events`: the stream that tells an open page the moment something changed (BW-55).

Each tab holds one `EventSource` on it (desk.js). The stream sends `event: changed` when the
BW-52 cursor moves; the page then asks `/live` what changed, exactly as a poll would, so what is
swapped in and what is left alone (the owner's words in the reply box) is decided in one place.

Between changes it sends a comment every `heartbeat` seconds, which keeps the Cloudflare tunnel
(it drops a response idle for 100 s) and Traefik from closing it, and lets the server notice a tab
that went away. After `lifetime` it ends, and the browser reconnects `retry` ms later: that bounds
how long a stream can hold up a restart, and each new stream starts from the cursor of that
moment; the page asks `/live` when it reconnects, so nothing is missed in between.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from time import monotonic

import anyio
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from wingman_leads.core.changes import ChangeFeed
from wingman_leads.core.live import Cursor, cursor
from wingman_leads.web.auth import require_login

router = APIRouter(dependencies=[Depends(require_login)])


@dataclass(frozen=True)
class StreamTiming:
    heartbeat: float = 15
    lifetime: float = 600
    retry_ms: int = 2000


@router.get("/events")
async def events(request: Request) -> StreamingResponse:
    deps = request.app.state.deps
    timing: StreamTiming = request.app.state.stream_timing

    def read_cursor() -> Cursor:
        with deps.session_factory() as session:
            return cursor(session)

    return StreamingResponse(
        stream(deps.changes, read_cursor, timing, request.is_disconnected),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            # nginx-style proxies (and some tunnels) would otherwise hold the events back.
            "X-Accel-Buffering": "no",
        },
    )


async def stream(feed: ChangeFeed, read_cursor, timing: StreamTiming, gone) -> AsyncIterator[str]:
    """The event stream: `changed` whenever the cursor moves, a heartbeat comment otherwise."""
    version = feed.version
    seen = await anyio.to_thread.run_sync(read_cursor)
    yield f"retry: {timing.retry_ms}\n: hello\n\n"
    ends = monotonic() + timing.lifetime
    sent = monotonic()
    while (left := ends - monotonic()) > 0:
        quiet = timing.heartbeat - (monotonic() - sent)
        version = await feed.wait(version, max(0, min(quiet, left)))
        if await gone():
            return
        # Read on a heartbeat too, in case something outside this process wrote to the database.
        now = await anyio.to_thread.run_sync(read_cursor)
        if now != seen:
            seen = now
            sent = monotonic()
            yield "event: changed\ndata: \n\n"
        elif monotonic() - sent >= timing.heartbeat:
            sent = monotonic()
            yield ": ping\n\n"
