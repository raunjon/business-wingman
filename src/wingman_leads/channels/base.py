"""What every channel (the simulator, the WhatsApp Cloud API, the relay) must provide."""

from typing import Protocol, runtime_checkable

# Why a channel couldn't send, in words the owner can act on. Keyed by `ChannelError.reason`;
# the dashboard shows these on the lead page.
SEND_FAILURES = {
    "window_closed": (
        "Not sent: WhatsApp says the 24-hour reply window has closed for this lead. Only an "
        "approved template can reach them now."
    ),
    "cannot_receive": (
        "Not sent: this number can't receive the message. It may not be on WhatsApp, or the "
        "lead may have stopped messages from businesses."
    ),
    "not_allowed": (
        "Not sent: a WhatsApp test number can only message numbers added to its allowed list "
        "in the Meta app."
    ),
    "token": (
        "Not sent: WhatsApp refused Wingman's access token (invalid, expired or missing a "
        "permission). Set a new WHATSAPP_ACCESS_TOKEN and restart Wingman."
    ),
    "rate_limited": (
        "Not sent: WhatsApp is limiting how fast this number can send. Wait a minute and try again."
    ),
    "blocked": (
        "Not sent: WhatsApp has restricted sending from this number (an account or policy "
        "block). Check the account in Meta's WhatsApp Manager."
    ),
    "unreachable": (
        "Not sent: WhatsApp couldn't be reached or had a problem of its own. Try again in a minute."
    ),
    "timeout": (
        "WhatsApp didn't answer in time, so Wingman can't tell whether the message was sent. "
        "Check with the lead before sending it again."
    ),
    "unclear": (
        "The connection to WhatsApp broke or its answer couldn't be read, so Wingman can't "
        "tell whether the message was sent. Check with the lead before sending it again."
    ),
    "no_relay": (
        "Not sent: this lead writes through your own system, and Wingman can't hand replies to "
        "it yet. Answer the lead from your own system."
    ),
    "refused": (
        "Not sent: WhatsApp refused the message for a reason Wingman doesn't recognise. The "
        "details are in the server log."
    ),
}

# Reasons where the message may have reached the lead anyway: sending it again could send it twice.
UNKNOWN_OUTCOMES = frozenset({"timeout", "unclear"})


class ChannelError(Exception):
    """A channel couldn't send (or can't tell whether it did). Nothing is stored for it.

    `reason` is a key of `SEND_FAILURES`; the message is that sentence, never a token, a
    request body or the text being sent.
    """

    def __init__(self, reason: str):
        if reason not in SEND_FAILURES:
            raise ValueError(f"unknown channel failure '{reason}'")
        self.reason = reason
        super().__init__(SEND_FAILURES[reason])


@runtime_checkable
class Channel(Protocol):
    """A way to reach leads. Only `MessagingCore` may call `send_text`."""

    name: str

    def send_text(self, to: str, text: str) -> str:
        """Send `text` to the lead with channel id `to`; return the channel's message id.

        Raises `ChannelError` when the message wasn't sent, or might not have been.
        """
        ...
