"""What every channel (the simulator now, the WhatsApp Cloud API later) must provide."""

from typing import Protocol, runtime_checkable


@runtime_checkable
class Channel(Protocol):
    """A way to reach leads. Only `MessagingCore` may call `send_text`."""

    name: str

    def send_text(self, to: str, text: str) -> str:
        """Send `text` to the lead with channel id `to`; return the channel's message id."""
        ...
