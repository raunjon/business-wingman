"""Keeping open pages current without a reload.

A page renders a hidden poller (`_live.html`) that asks the same page again every few seconds
with `v`, a token of what it showed. If the token still matches, the answer is 204 and htmx
swaps nothing, so nothing flickers and the scroll position holds. Otherwise the page comes back
whole and htmx takes only the parts the poller names (`oob`): lists and conversations, never a
reply box the owner may be typing in.

Push updates (server-sent events) could replace the polling later; the pages wouldn't change.
"""

import hashlib
import json
from dataclasses import dataclass
from urllib.parse import urlencode

from fastapi.responses import Response

POLL_SECONDS = 3


@dataclass(frozen=True)
class Live:
    url: str
    # Ids of the parts a changed page replaces, for hx-select-oob.
    oob: str
    seconds: int = POLL_SECONDS


def token(shown: object) -> str:
    """A short fingerprint of what a page shows. Anything JSON can write, dates as text."""
    encoded = json.dumps(shown, sort_keys=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def live(path: str, version: str, *part_ids: str, **params: str) -> Live:
    query = urlencode({"v": version, **params})
    return Live(url=f"{path}?{query}", oob=",".join(f"#{p}" for p in part_ids))


def unchanged() -> Response:
    return Response(status_code=204)
