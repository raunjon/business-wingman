"""Sending to a lead's WhatsApp through Meta's Cloud API (the Graph API), per decision D5.

One call per message: `POST /<phone-number-id>/messages` with a text body and the system-user
token as a bearer header. Every failure becomes a `ChannelError` whose reason the owner can act
on. Nothing is retried here: after a timeout Meta may have delivered the message, and a retry
could send it twice.
"""

import logging

import httpx

from wingman_leads.channels.base import SEND_FAILURES, ChannelError

log = logging.getLogger(__name__)

GRAPH_URL = "https://graph.facebook.com"
DEFAULT_GRAPH_VERSION = "v23.0"
# A send runs while the owner waits on the page (and holds the lead's row lock), so keep it short.
TIMEOUT = httpx.Timeout(10.0, connect=5.0)

# Meta's error codes (https://developers.facebook.com/docs/whatsapp/cloud-api/support/error-codes)
# by what the owner should do about them. Codes not listed are "refused".
_REASONS_BY_CODE = {
    131047: "window_closed",  # re-engagement: more than 24 hours since the lead's last message
    131026: "cannot_receive",  # undeliverable: not on WhatsApp, old app, blocked businesses
    131021: "cannot_receive",  # recipient is the sending number itself
    131030: "not_allowed",  # test number: recipient not in the allowed list
    190: "token",  # access token expired or invalid
    10: "token",  # permission denied
    4: "rate_limited",  # app-level call limit
    80007: "rate_limited",  # WhatsApp Business Account rate limit
    130429: "rate_limited",  # throughput limit
    131048: "rate_limited",  # spam rate limit
    131056: "rate_limited",  # too many messages to one lead
    368: "blocked",  # temporarily blocked for a policy violation
    131031: "blocked",  # account locked
}


# Errors raised before any of the request reaches Meta. Every other transport error may come
# after Meta received it.
_NOT_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.UnsupportedProtocol,
    httpx.LocalProtocolError,
    httpx.ProxyError,
)


class WhatsAppCloudChannel:
    name = "whatsapp_cloud"
    # Meta reports delivered, read and failed later through the webhook.
    reports_delivery = True

    def __init__(
        self,
        token: str,
        phone_number_id: str,
        *,
        version: str = DEFAULT_GRAPH_VERSION,
        client: httpx.Client,
    ):
        # The token is only ever put in the Authorization header: never in a URL, a log line or
        # an exception.
        self._headers = {"Authorization": f"Bearer {token}"}
        self._url = f"{GRAPH_URL}/{version}/{phone_number_id}/messages"
        self._client = client

    def send_text(self, to: str, text: str) -> str:
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": text},
        }
        try:
            response = self._client.post(
                self._url, json=payload, headers=self._headers, timeout=TIMEOUT
            )
        except _NOT_SENT as error:
            # Failed before the request left: certainly not sent, safe to try again.
            raise _failed("unreachable", type(error).__name__) from None
        except (httpx.ReadTimeout, httpx.WriteTimeout) as error:
            # The request may have reached Meta and been sent.
            raise _failed("timeout", type(error).__name__) from None
        except httpx.HTTPError as error:
            # Anything else (a dropped connection, a broken answer) may come after Meta got the
            # request, so whether it was sent is unknown: "Not sent, try again" could send twice.
            raise _failed("unclear", type(error).__name__) from None

        try:
            body = response.json()
        except ValueError:
            body = None

        if response.is_success:
            message_id = _message_id(body)
            if message_id is None:
                raise _failed("unclear", f"HTTP {response.status_code}, no message id")
            return message_id

        error = body.get("error") if isinstance(body, dict) else None
        error = error if isinstance(error, dict) else {}
        code = error.get("code")
        reason = _reason(response.status_code, code)
        raise _failed(
            reason,
            f"HTTP {response.status_code}, code {code}, subcode {error.get('error_subcode')}, "
            f"fbtrace_id {error.get('fbtrace_id')}",
        )


def _message_id(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict):
        return None
    message_id = messages[0].get("id")
    return message_id if isinstance(message_id, str) and message_id else None


def _reason(status: int, code: object) -> str:
    if isinstance(code, int) and not isinstance(code, bool):
        if code in _REASONS_BY_CODE:
            return _REASONS_BY_CODE[code]
        if 200 <= code <= 299:  # Graph API permission errors
            return "token"
    if status == 401:
        return "token"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "unreachable"
    return "refused"


def _failed(reason: str, detail: str) -> ChannelError:
    # Only codes and ids from Meta's answer are logged: not its message text (which can echo
    # the request), the token, or what was being sent.
    log.warning("WhatsApp send failed (%s): %s", reason, detail)
    return ChannelError(reason)


def delivery_failure(code: object) -> str:
    """The owner's sentence for a message Meta accepted but later reported as failed."""
    reason = _reason(0, code)
    if reason == "refused":
        known = isinstance(code, int) and not isinstance(code, bool)
        return (
            f"WhatsApp couldn't deliver it (error {code})."
            if known
            else ("WhatsApp couldn't deliver it.")
        )
    sentence = SEND_FAILURES[reason].removeprefix("Not sent: ")
    return sentence[:1].upper() + sentence[1:]
