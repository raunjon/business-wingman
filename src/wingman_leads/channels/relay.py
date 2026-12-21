"""The channel for leads a business's own system passes in through the messaging API.

That system receives the lead's messages (say, from Meta's webhook) and delivers replies itself.
Handing Wingman's replies to it comes with the relay webhook (BW-35); until then a reply to such a
lead is refused with a sentence telling the owner to answer from their own system.
"""

from wingman_leads.channels.base import ChannelError


class RelayChannel:
    name = "relay"

    def send_text(self, to: str, text: str) -> str:
        raise ChannelError("no_relay")
