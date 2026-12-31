"""`/events`: the stream that tells an open page the moment something changed (BW-55).

Each tab holds one `EventSource` on it (desk.js). The stream sends `event: changed` when the
BW-52 cursor moves; the page then asks `/live` what changed, exactly as a poll would, so what is
swapped in and what is left alone (the owner's words in the reply box) is decided in one place.

Between changes it sends a comment every `heartbeat` seconds, which keeps the Cloudflare tunnel
(it drops a response idle for 100 s) and Traefik from closing it, and lets the server notice a tab
that went away. After `lifetime` it ends, and the browser reconnects `retry` ms later: that bounds
how long a stream can hold up a restart. Each stream opens with `changed`, sent once it has read
the cursor it compares against, so the page's ask reads at least that cursor: nothing written
while the stream was down, or before that read, goes unannounced.

The stream is of the workspace the page shows (`ws`, BW-126): a change in another one
wakes nothing in it. The dashboard may have been switched to another since; `/live`, which
the page asks, tells it so.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from time import monotonic

import anyio
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from wingman_leads.core.changes import ChangeFeed
from wingman_leads.core.live import Cursor, cursor
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID
from wingman_leads.web.auth import require_login

router = APIRouter(dependencies=[Depends(require_login)])


@dataclass(frozen=True)
class StreamTiming:
    heartbeat: float = 15
    lifetime: float = 600
    retry_ms: int = 2000


@router.get("/events")
async def events(request: Request, ws: int = DEFAULT_WORKSPACE_ID) -> StreamingResponse:
    deps = request.app.state.deps
    timing: StreamTiming = request.app.state.stream_timing

    def read_cursor() -> Cursor:
        with deps.session_factory() as session:
            return cursor(session, ws)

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
    # Not on the browser's `open`, which comes with the headers, before this read: an ask then
    # could see an older cursor than `seen`, and a write in between would never be announced.
    yield f"retry: {timing.retry_ms}\nevent: changed\ndata: \n\n"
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
