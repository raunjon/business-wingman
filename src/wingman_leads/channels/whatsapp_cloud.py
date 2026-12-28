"""Sending to a lead's WhatsApp through Meta's Cloud API (the Graph API), per decision D5.

One call per message: `POST /<phone-number-id>/messages` with a text body (or a template and its
values, BW-81) and the system-user
token as a bearer header. Every failure becomes a `ChannelError` whose reason the owner can act
on. Nothing is retried here: after a timeout Meta may have delivered the message, and a retry
could send it twice.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass

import httpx

from wingman_leads.channels.base import SEND_FAILURES, ChannelError

log = logging.getLogger(__name__)

GRAPH_URL = "https://graph.facebook.com"
DEFAULT_GRAPH_VERSION = "v23.0"
# A send runs while the owner waits on the page (and holds the lead's row lock), so keep it short.
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
# The most text Meta takes in the body of an interactive (reply buttons) message.
MAX_INTERACTIVE_BODY = 1024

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


# What the settings page's "Check connection" tells the owner when Meta can't confirm the number.
CHECK_FAILURES = {
    "token": (
        "WhatsApp refused Wingman's access token (invalid, expired or missing a permission). "
        "Set a new WHATSAPP_ACCESS_TOKEN and restart Wingman."
    ),
    "refused": (
        "WhatsApp refused to describe the number. Check that WHATSAPP_PHONE_NUMBER_ID is the "
        "number's id (WhatsApp > API Setup in the Meta app) and that the token's system user "
        "has access to it. The error code is in the server log."
    ),
    "rate_limited": "WhatsApp is limiting calls from this app. Wait a minute and check again.",
    "blocked": (
        "WhatsApp has restricted this number (an account or policy block). Check the account "
        "in Meta's WhatsApp Manager."
    ),
    "unreachable": (
        "WhatsApp couldn't be reached or had a problem of its own. Check again in a minute."
    ),
}
_CHECK_FIELDS = "display_phone_number,verified_name,quality_rating"


@dataclass(frozen=True)
class NumberCheck:
    """What Meta says about the configured number. Any field Meta leaves out is None."""

    display_phone_number: str | None
    verified_name: str | None
    quality_rating: str | None


class CheckError(Exception):
    """Meta couldn't confirm the number. `reason` is a key of `CHECK_FAILURES`; the message is
    that sentence, never a token or Meta's own error text."""

    def __init__(self, reason: str):
        if reason not in CHECK_FAILURES:
            raise ValueError(f"unknown check failure '{reason}'")
        self.reason = reason
        super().__init__(CHECK_FAILURES[reason])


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
        self._number_url = f"{GRAPH_URL}/{version}/{phone_number_id}"
        self._url = f"{self._number_url}/messages"
        self._client = client

    def send_text(self, to: str, text: str, *, buttons: Sequence[str] = ()) -> str:
        """Send free text, or with `buttons` (BW-94) an interactive message with up to three
        reply buttons under it. Both need the 24-hour window. A tapped button comes back
        through the webhook as an `interactive` `button_reply`, stored as the lead's text."""
        payload: dict = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
        }
        if buttons:
            if len(text) > MAX_INTERACTIVE_BODY:
                # Meta would refuse it; nothing has been sent, so the owner can shorten it.
                raise _failed("too_long_for_buttons", f"{len(text)} characters with buttons")
            payload["type"] = "interactive"
            payload["interactive"] = {
                "type": "button",
                "body": {"text": text},
                "action": {
                    "buttons": [
                        {"type": "reply", "reply": {"id": f"button-{number}", "title": title}}
                        for number, title in enumerate(buttons, start=1)
                    ]
                },
            }
        else:
            payload["type"] = "text"
            payload["text"] = {"preview_url": False, "body": text}
        return self._post_message(payload)

    def send_template(self, to: str, name: str, language: str, components: list[dict]) -> str:
        """Send an approved template with its variable values (BW-81). Allowed outside the
        24-hour window. Fails like `send_text`."""
        template: dict = {"name": name, "language": {"code": language}}
        if components:
            template["components"] = components
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "template",
            "template": template,
        }
        return self._post_message(payload)

    def _post_message(self, payload: dict) -> str:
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

    def check_number(self) -> NumberCheck:
        """Ask Meta about the configured number: proves the token, the phone number id and the
        Graph version work together, without sending anything. A read, so any failure is safe
        to try again."""
        try:
            response = self._client.get(
                self._number_url,
                params={"fields": _CHECK_FIELDS},
                headers=self._headers,
                timeout=TIMEOUT,
            )
        except httpx.HTTPError as error:
            raise _check_failed("unreachable", type(error).__name__) from None

        try:
            body = response.json()
        except ValueError:
            body = None

        if response.is_success:
            if not isinstance(body, dict):
                raise _check_failed("unreachable", f"HTTP {response.status_code}, no JSON body")
            return NumberCheck(
                display_phone_number=_text(body.get("display_phone_number")),
                verified_name=_text(body.get("verified_name")),
                quality_rating=_text(body.get("quality_rating")),
            )

        error = body.get("error") if isinstance(body, dict) else None
        error = error if isinstance(error, dict) else {}
        code = error.get("code")
        reason = _reason(response.status_code, code)
        raise _check_failed(
            reason if reason in CHECK_FAILURES else "refused",
            f"HTTP {response.status_code}, code {code}, subcode {error.get('error_subcode')}, "
            f"fbtrace_id {error.get('fbtrace_id')}",
        )


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _check_failed(reason: str, detail: str) -> CheckError:
    log.warning("WhatsApp number check failed (%s): %s", reason, detail)
    return CheckError(reason)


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
