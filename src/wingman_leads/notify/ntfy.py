"""Phone notifications through ntfy (https://ntfy.sh or a self-hosted server)."""

import logging
from base64 import b64encode

import httpx

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10.0


class NtfyNotifier:
    def __init__(self, base_url: str, topic: str, client: httpx.Client):
        # The topic works like a password (anyone who knows it can read the notifications),
        # so it is never logged.
        self._url = f"{base_url.rstrip('/')}/{topic}"
        self._client = client

    def notify(self, title: str, body: str, url: str) -> None:
        headers = {"Title": _header_value(title), "Click": url}
        try:
            response = self._client.post(
                self._url, content=body.encode(), headers=headers, timeout=TIMEOUT_SECONDS
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            log.warning("ntfy notification failed: HTTP %s", error.response.status_code)
        except httpx.HTTPError as error:
            log.warning("ntfy notification failed: %s", type(error).__name__)


def _header_value(text: str) -> str:
    """HTTP headers are ASCII; ntfy decodes RFC 2047 encoded words for anything else.

    One encoded word on one line: email-style folding (what `email.header.Header` does for long
    values) puts a newline in the value, which HTTP clients refuse to send.
    """
    if text.isascii() and "\n" not in text and "\r" not in text:
        return text
    return f"=?utf-8?b?{b64encode(text.encode()).decode()}?="
