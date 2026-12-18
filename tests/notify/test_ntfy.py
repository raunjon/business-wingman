import logging
from email.header import decode_header

import httpx
import pytest

from wingman_leads.notify.base import NullNotifier, make_notifier
from wingman_leads.notify.ntfy import NtfyNotifier


def recording_client(requests, status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_posts_title_and_click():
    requests = []
    notifier = NtfyNotifier("https://ntfy.example.com/", "wingman-abc", recording_client(requests))

    notifier.notify(
        "Draft needs approval",
        "'price' is set to approval",
        "https://wingman.example.com/leads/7",
    )

    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == "https://ntfy.example.com/wingman-abc"
    assert request.headers["Title"] == "Draft needs approval"
    assert request.headers["Click"] == "https://wingman.example.com/leads/7"
    assert request.content.decode() == "'price' is set to approval"


def test_non_ascii_title_is_encoded():
    requests = []
    notifier = NtfyNotifier("https://ntfy.example.com", "t", recording_client(requests))

    notifier.notify("Café draft ✓", "body ₹", "https://w.example.com/leads/1")

    assert requests[0].headers["Title"].startswith("=?utf-8?b?")
    assert requests[0].content.decode() == "body ₹"


@pytest.mark.parametrize("status", [500, 403])
def test_error_status_swallowed_and_logged(caplog, status):
    notifier = NtfyNotifier(
        "https://ntfy.example.com", "secret-topic", recording_client([], status)
    )

    with caplog.at_level(logging.WARNING):
        notifier.notify("t", "b", "https://w.example.com/leads/1")

    assert "ntfy" in caplog.text
    assert "secret-topic" not in caplog.text


def test_errors_swallowed(caplog):
    def handler(request):
        raise httpx.ConnectError("no route to host")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = NtfyNotifier("https://ntfy.example.com", "secret-topic", client)

    with caplog.at_level(logging.WARNING):
        notifier.notify("t", "b", "https://w.example.com/leads/1")  # must not raise

    assert "ConnectError" in caplog.text
    assert "secret-topic" not in caplog.text


def test_null_notifier_does_nothing():
    NullNotifier().notify("t", "b", "https://w.example.com/leads/1")


@pytest.mark.parametrize(
    ("url", "topic", "kind"),
    [
        ("https://ntfy.example.com", "wingman-abc", NtfyNotifier),
        (None, "wingman-abc", NullNotifier),
        ("https://ntfy.example.com", None, NullNotifier),
        ("", "", NullNotifier),
    ],
)
def test_make_notifier_uses_ntfy_only_when_configured(url, topic, kind):
    notifier = make_notifier(url, topic, httpx.Client())

    assert isinstance(notifier, kind)


def test_long_non_ascii_title_is_one_header_line():
    requests = []
    notifier = NtfyNotifier("https://ntfy.example.com", "t", recording_client(requests))
    title = "Café notification needs approval ✓ " * 4

    notifier.notify(title, "b", "https://w.example.com/leads/1")

    value = requests[0].headers["Title"]
    assert "\n" not in value and "\r" not in value
    decoded = "".join(
        part.decode(charset) if isinstance(part, bytes) else part
        for part, charset in decode_header(value)
    )
    assert decoded == title
