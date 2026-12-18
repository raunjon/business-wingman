"""Fetching a business's offerings from its own JSON endpoint (`offerings_url` in settings.yaml).

A fetch either returns the response body or raises ``OfferingsFetchError`` with one plain
line saying what went wrong. That line never quotes the response body or the token, so it is
safe to log and to show on the Settings page.

Every accepted body is saved to disk with the URL it came from, so a restart while the API
is down still starts with real offerings.
"""

import json
import logging
import os
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

# Short: a slow API must not hold up a start, a Reload click or a refresh for long.
FETCH_TIMEOUT_SECONDS = 5.0
# Far above any real offerings list; a bigger answer is refused instead of read into memory.
MAX_BODY_BYTES = 2 * 1024 * 1024


def api_token(secret) -> str | None:
    """The token from a settings SecretStr, or None if it is unset or blank."""
    value = secret.get_secret_value().strip() if secret is not None else ""
    return value or None


class OfferingsFetchError(Exception):
    """The offerings could not be fetched; the message is one safe, plain-language line."""


class OfferingsApi:
    """Fetches offerings over HTTP and keeps the last accepted copy on disk."""

    def __init__(
        self,
        *,
        token: str | None = None,
        saved_copy: Path | None = None,
        client: httpx.Client | None = None,
        timeout: float = FETCH_TIMEOUT_SECONDS,
    ):
        self._token = token or None
        self._saved_copy = saved_copy
        # Redirects are not followed: one could lead off https, or to a host the token isn't for.
        self._client = client or httpx.Client(follow_redirects=False)
        self._timeout = timeout

    def fetch(self, url: str) -> bytes:
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            with self._client.stream("GET", url, headers=headers, timeout=self._timeout) as resp:
                if resp.status_code != 200:
                    raise OfferingsFetchError(
                        f"offerings API: answered HTTP {resp.status_code} (expected 200)"
                    )
                body = bytearray()
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > MAX_BODY_BYTES:
                        raise OfferingsFetchError(
                            f"offerings API: the response is larger than {MAX_BODY_BYTES} bytes"
                        )
                return bytes(body)
        except httpx.TimeoutException:
            raise OfferingsFetchError(
                f"offerings API: no answer within {self._timeout:g} seconds"
            ) from None
        except httpx.HTTPError as exc:
            raise OfferingsFetchError(
                f"offerings API: could not be reached ({type(exc).__name__})"
            ) from None

    def saved(self, url: str) -> bytes | None:
        """The last accepted body for `url`; None if there is none, or it came from another URL."""
        if self._saved_copy is None:
            return None
        try:
            stored = json.loads(self._saved_copy.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning("saved offerings copy could not be read (%s)", type(exc).__name__)
            return None
        if not isinstance(stored, dict) or stored.get("url") != url:
            return None
        body = stored.get("body")
        return body.encode("utf-8") if isinstance(body, str) else None

    def save(self, url: str, body: bytes) -> None:
        """Keep `body` as the last accepted copy. A failure is logged; serving goes on."""
        if self._saved_copy is None:
            return
        path = self._saved_copy
        tmp = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"url": url, "body": body.decode("utf-8")}
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, path)  # never a half-written copy, even if the process dies here
        except (OSError, UnicodeDecodeError) as exc:
            log.warning("saving the offerings copy failed (%s)", type(exc).__name__)
