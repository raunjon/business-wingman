"""Telling the owner, on their phone, that something needs them.

A notification carries a title, a short reason and a link to the lead. It never carries a
lead's message text or phone number.
"""

from typing import Protocol

import httpx

from wingman_leads.notify.ntfy import NtfyNotifier

# The title of every "something needs you" notification.
NOTIFY_TITLE = "Wingman: a reply needs you"


class Notifier(Protocol):
    def notify(self, title: str, body: str, url: str) -> None:
        """Send one notification. Never raises: a failed notification must not block a draft."""
        ...


class NullNotifier:
    """For tests, and for owners who don't use ntfy."""

    def notify(self, title: str, body: str, url: str) -> None:
        return None


def make_notifier(ntfy_url: str | None, ntfy_topic: str | None, client: httpx.Client) -> Notifier:
    """ntfy when both its URL and topic are set, otherwise a notifier that does nothing."""
    if ntfy_url and ntfy_topic:
        return NtfyNotifier(ntfy_url, ntfy_topic, client)
    return NullNotifier()
