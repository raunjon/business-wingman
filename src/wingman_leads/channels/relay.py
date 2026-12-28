"""Handing replies to a business's own system, which delivers them (the `relay` channel).

Leads that system passes in through the messaging API live on this channel, and every reply to
them goes back through it, never through the Cloud API. One call per reply: a JSON `POST` to
`RELAY_SEND_URL`, signed so the system can tell it came from Wingman:

    X-Wingman-Timestamp: <unix seconds>
    X-Wingman-Signature-256: sha256=<hex HMAC-SHA256 of "<timestamp>.<raw body>", key RELAY_SECRET>
    Idempotency-Key: <the body's idempotency_key>

The body is `{"lead": {"external_id", "wingman_id"}, "text", "draft_id", "idempotency_key"}`,
plus `"buttons": [<one to three titles>]` when the reply carries tap buttons (BW-94), which the
system sends as WhatsApp reply buttons under the text.

A 2xx answer with `{"message_id": "<the system's id, e.g. Meta's wamid>"}` means accepted; the
system reports delivery later on `POST /api/messages/{id}/status`. Every other answer becomes a
`ChannelError`. Nothing is retried here: after a timeout the system may have sent the reply.

Without a relay URL every reply to such a lead is refused with a sentence (`no_relay`). The URL
and secret come from `target` on each send when it is given (`core/integration.py`: what your
system set over the API, else `.env`), so a change applies to the next reply with no restart.
"""

import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable, Sequence
from typing import Protocol

import httpx

from wingman_leads.channels.base import ChannelError, SendContext

log = logging.getLogger(__name__)

# The owner may be waiting on the page, holding the lead's row lock.
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
# A receiver should refuse signatures older than this (a replay).
MAX_AGE_SECONDS = 300

_NOT_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.UnsupportedProtocol,
    httpx.LocalProtocolError,
    httpx.ProxyError,
)


class _Target(Protocol):
    url: str
    secret: str


class RelayChannel:
    name = "relay"
    # The system reports delivered, read and failed later.
    reports_delivery = True
    wants_context = True

    def __init__(
        self,
        send_url: str | None = None,
        secret: str | None = None,
        *,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
        target: Callable[[], _Target | None] | None = None,
    ):
        self._url = send_url
        self._secret = secret.encode() if secret else b""
        self._client = client
        self._clock = clock
        self._target = target

    def _current(self) -> tuple[str | None, bytes]:
        """The URL and secret for this send: `target`'s now, else the fixed ones."""
        if self._target is None:
            return self._url, self._secret
        target = self._target()
        return (None, b"") if target is None else (target.url, target.secret.encode())

    def send_text(
        self, to: str, text: str, *, context: SendContext, buttons: Sequence[str] = ()
    ) -> str:
        url, secret = self._current()
        if not url or self._client is None:
            raise ChannelError("no_relay")
        payload: dict = {
            "lead": {"external_id": to, "wingman_id": context.lead_id},
            "text": text,
        }
        if buttons:
            # Tap buttons (BW-94) for the system to send with the text; left out without any.
            payload["buttons"] = list(buttons)
        payload["draft_id"] = context.draft_id
        payload["idempotency_key"] = context.idempotency_key
        body = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        timestamp = str(int(self._clock()))
        headers = {
            "Content-Type": "application/json",
            "Idempotency-Key": context.idempotency_key,
            "X-Wingman-Timestamp": timestamp,
            "X-Wingman-Signature-256": "sha256=" + sign(secret, timestamp, body),
        }
        try:
            response = self._client.post(url, content=body, headers=headers, timeout=TIMEOUT)
        except _NOT_SENT as error:
            raise _failed("relay_unreachable", type(error).__name__) from None
        except (httpx.ReadTimeout, httpx.WriteTimeout) as error:
            raise _failed("relay_timeout", type(error).__name__) from None
        except httpx.HTTPError as error:
            raise _failed("relay_unclear", type(error).__name__) from None

        if response.status_code >= 500:
            raise _failed("relay_unreachable", f"HTTP {response.status_code}")
        if not response.is_success:
            raise _failed("relay_refused", f"HTTP {response.status_code}")
        try:
            answer = response.json()
        except ValueError:
            answer = None
        message_id = answer.get("message_id") if isinstance(answer, dict) else None
        if not isinstance(message_id, str) or not message_id.strip():
            raise _failed("relay_unclear", f"HTTP {response.status_code}, no message_id")
        return message_id.strip()


def sign(secret: bytes, timestamp: str, body: bytes) -> str:
    """The hex HMAC-SHA256 of `<timestamp>.<body>`: what X-Wingman-Signature-256 carries."""
    return hmac.new(secret, timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def verify_signature(
    secret: str, body: bytes, timestamp: str, header: str, *, now: float | None = None
) -> bool:
    """What a receiver does: the signature matches and is at most MAX_AGE_SECONDS old."""
    try:
        age = (time.time() if now is None else now) - int(timestamp)
    except ValueError:
        return False
    if abs(age) > MAX_AGE_SECONDS:
        return False
    expected = "sha256=" + sign(secret.encode(), timestamp, body)
    return hmac.compare_digest(expected, header)


def _failed(reason: str, detail: str) -> ChannelError:
    # Only the status code or error type: never the body (it can echo the reply), the lead's id
    # or the secret.
    log.warning("Relay send failed (%s): %s", reason, detail)
    return ChannelError(reason)
