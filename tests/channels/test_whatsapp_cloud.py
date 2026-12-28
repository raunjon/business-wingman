import json
import logging

import httpx
import pytest
from sqlalchemy import select

from wingman_leads.channels.base import SEND_FAILURES, Channel, ChannelError
from wingman_leads.channels.whatsapp_cloud import (
    CHECK_FAILURES,
    CheckError,
    NumberCheck,
    WhatsAppCloudChannel,
)
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.db.models import Message

TOKEN = "EAAG-secret-system-user-token"
PHONE_ID = "106540352242922"
LEAD = "919812345678"
WAMID = "wamid.HBgMOTE5ODEyMzQ1Njc4FQIAERgSNUQ1"


def ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "messaging_product": "whatsapp",
            "contacts": [{"input": LEAD, "wa_id": LEAD}],
            "messages": [{"id": WAMID}],
        },
    )


def meta_error(code: int, status: int = 400, subcode: int | None = None):
    error = {
        "message": f"(#{code}) something",
        "type": "OAuthException",
        "code": code,
        "fbtrace_id": "AbCdEf",
    }
    if subcode is not None:
        error["error_subcode"] = subcode

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": error})

    return handler


def channel(handler, requests: list | None = None) -> WhatsAppCloudChannel:
    def recording(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        return handler(request)

    client = httpx.Client(transport=httpx.MockTransport(recording))
    return WhatsAppCloudChannel(TOKEN, PHONE_ID, version="v23.0", client=client)


def failure(handler) -> ChannelError:
    with pytest.raises(ChannelError) as raised:
        channel(handler).send_text(LEAD, "Hello")
    return raised.value


def test_is_a_channel():
    assert isinstance(channel(ok), Channel)
    assert channel(ok).name == "whatsapp_cloud"


def test_send_posts_text_with_bearer_token_and_returns_the_wamid():
    requests = []

    message_id = channel(ok, requests).send_text(LEAD, "The Mixer is ₹1500.\nSee you!")

    assert message_id == WAMID
    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == f"https://graph.facebook.com/v23.0/{PHONE_ID}/messages"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": LEAD,
        "type": "text",
        "text": {"preview_url": False, "body": "The Mixer is ₹1500.\nSee you!"},
    }


def test_send_template_posts_the_template_and_its_values():
    requests = []
    components = [{"type": "body", "parameters": [{"type": "text", "text": "Asha"}]}]

    wamid = channel(ok, requests).send_template(LEAD, "event_welcome", "en", components)

    assert wamid == WAMID
    [request] = requests
    assert request.url == f"https://graph.facebook.com/v23.0/{PHONE_ID}/messages"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert json.loads(request.content) == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": LEAD,
        "type": "template",
        "template": {"name": "event_welcome", "language": {"code": "en"}, "components": components},
    }


def test_send_template_fails_like_text():
    with pytest.raises(ChannelError) as error:
        channel(meta_error(131030)).send_template(LEAD, "event_welcome", "en", [])
    assert error.value.reason == "not_allowed"


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (131047, "window_closed"),
        (131026, "cannot_receive"),
        (131021, "cannot_receive"),
        (131030, "not_allowed"),
        (190, "token"),
        (10, "token"),
        (200, "token"),
        (4, "rate_limited"),
        (80007, "rate_limited"),
        (130429, "rate_limited"),
        (131048, "rate_limited"),
        (131056, "rate_limited"),
        (368, "blocked"),
        (131031, "blocked"),
        (100, "refused"),
        (131000, "refused"),
    ],
)
def test_meta_errors_become_a_plain_sentence(code, reason):
    error = failure(meta_error(code))

    assert error.reason == reason
    assert str(error) == SEND_FAILURES[reason]


def test_http_status_without_a_known_code():
    assert failure(lambda r: httpx.Response(401, json={"error": {}})).reason == "token"
    assert failure(lambda r: httpx.Response(429, json={"error": {}})).reason == "rate_limited"
    assert failure(lambda r: httpx.Response(503, json={"error": {}})).reason == "unreachable"
    assert failure(lambda r: httpx.Response(400, json={"error": {}})).reason == "refused"


def test_known_code_wins_over_a_5xx_status():
    assert failure(meta_error(131026, status=500)).reason == "cannot_receive"


def test_non_json_replies():
    assert failure(lambda r: httpx.Response(502, text="<html>Bad gateway</html>")).reason == (
        "unreachable"
    )
    assert failure(lambda r: httpx.Response(400, text="nope")).reason == "refused"
    # Meta said yes but gave no message id: it may well have been sent.
    assert failure(lambda r: httpx.Response(200, text="<html>ok</html>")).reason == "unclear"
    assert failure(lambda r: httpx.Response(200, json={"messages": []})).reason == "unclear"
    assert failure(lambda r: httpx.Response(200, json=[1, 2])).reason == "unclear"


def test_connection_error_is_unreachable():
    def down(request):
        raise httpx.ConnectError("connection refused", request=request)

    assert failure(down).reason == "unreachable"


def test_connect_timeout_is_unreachable():
    def slow(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    assert failure(slow).reason == "unreachable"


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.PoolTimeout,
        httpx.UnsupportedProtocol,
        httpx.LocalProtocolError,
        httpx.ProxyError,
    ],
)
def test_failures_before_the_request_leaves_are_not_sent(error):
    def fail(request):
        raise error("failed", request=request)

    assert failure(fail).reason == "unreachable"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (httpx.ReadTimeout, "timeout"),
        (httpx.WriteTimeout, "timeout"),
        # The request may have reached Meta before the connection dropped.
        (httpx.ReadError, "unclear"),
        (httpx.WriteError, "unclear"),
        (httpx.RemoteProtocolError, "unclear"),
        (httpx.CloseError, "unclear"),
    ],
)
def test_failures_after_the_request_may_have_left_are_an_unknown_outcome(error, reason):
    def fail(request):
        raise error("failed", request=request)

    assert failure(fail).reason == reason


def test_read_timeout_is_timeout():
    def slow(request):
        raise httpx.ReadTimeout("timed out", request=request)

    assert failure(slow).reason == "timeout"


def test_request_uses_a_short_timeout():
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"])
        return ok(request)

    channel(handler).send_text(LEAD, "Hi")

    assert seen[0]["read"] <= 15 and seen[0]["connect"] <= 10


def test_token_never_in_error_text_or_logs(caplog):
    def leaky(request):
        # Even if Meta (or a proxy) echoed the request back, the token stays out.
        return httpx.Response(400, json={"error": {"code": 100, "message": f"bad {TOKEN}"}})

    with caplog.at_level(logging.DEBUG):
        error = failure(leaky)
        try:
            channel(lambda r: httpx.Response(502, text=f"echo {TOKEN}")).send_text(LEAD, "Hi")
        except ChannelError as other:
            assert TOKEN not in str(other) and TOKEN not in repr(other)

    assert TOKEN not in str(error) and TOKEN not in repr(error)
    assert TOKEN not in caplog.text
    assert "100" in caplog.text  # the log still says which error it was


def test_log_keeps_the_lead_text_out(caplog):
    with caplog.at_level(logging.DEBUG):
        failure(meta_error(131026))
    assert "Hello" not in caplog.text


def test_every_reason_has_a_sentence():
    for reason, sentence in SEND_FAILURES.items():
        assert sentence.endswith("."), reason
        assert str(ChannelError(reason)) == sentence


def test_unknown_reason_is_a_programming_error():
    with pytest.raises(ValueError):
        ChannelError("no-such-reason")


# Through the messaging core, the only code that sends.


@pytest.fixture
def core_with(session, now):
    def make(handler):
        core = MessagingCore({"whatsapp_cloud": channel(handler)}, lambda: 20)
        result = core.receive_inbound(
            session,
            channel="whatsapp_cloud",
            external_lead_id=LEAD,
            external_message_id="wamid.in-1",
            kind="text",
            body="How much?",
            received_at=now,
        )
        return core, result.lead_id

    return make


def test_core_stores_the_wamid(session, now, core_with):
    core, lead_id = core_with(ok)

    message_id = core.send_text(session, lead_id=lead_id, text="₹1500", sender="owner", now=now)

    message = session.get(Message, message_id)
    assert message.external_id == WAMID
    assert message.channel == "whatsapp_cloud"


def test_core_stores_nothing_when_meta_refuses(session, now, core_with):
    core, lead_id = core_with(meta_error(131026))

    with pytest.raises(ChannelError):
        core.send_text(session, lead_id=lead_id, text="₹1500", sender="owner", now=now)

    assert session.scalars(select(Message).where(Message.direction == "out")).all() == []


# The settings page's "Check connection": ask Meta about the configured number.


def number_info(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "display_phone_number": "+91 98100 00000",
            "verified_name": "EventCo",
            "quality_rating": "GREEN",
            "id": PHONE_ID,
        },
    )


def test_check_asks_meta_about_the_number():
    requests = []

    number = channel(number_info, requests).check_number()

    assert number == NumberCheck(
        display_phone_number="+91 98100 00000", verified_name="EventCo", quality_rating="GREEN"
    )
    (request,) = requests
    assert request.method == "GET"
    assert request.url.path == f"/v23.0/{PHONE_ID}"
    assert request.url.params["fields"] == "display_phone_number,verified_name,quality_rating"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in str(request.url)


def test_check_tolerates_missing_fields():
    number = channel(lambda r: httpx.Response(200, json={"id": PHONE_ID})).check_number()

    assert number == NumberCheck(display_phone_number=None, verified_name=None, quality_rating=None)


@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (meta_error(190, status=401), "token"),
        (meta_error(100), "refused"),  # wrong phone number id, or no access to it
        (meta_error(4), "rate_limited"),
        (lambda r: httpx.Response(503, text="down"), "unreachable"),
        (lambda r: httpx.Response(200, text="not json"), "unreachable"),
    ],
)
def test_check_failures(handler, reason):
    with pytest.raises(CheckError) as raised:
        channel(handler).check_number()

    assert raised.value.reason == reason
    assert str(raised.value) == CHECK_FAILURES[reason]


@pytest.mark.parametrize("error", [httpx.ConnectError("no"), httpx.ReadTimeout("slow")])
def test_check_transport_errors_are_unreachable(error):
    def handler(request):
        raise error

    with pytest.raises(CheckError) as raised:
        channel(handler).check_number()

    assert raised.value.reason == "unreachable"


def test_every_check_reason_has_a_sentence_without_secrets():
    for sentence in CHECK_FAILURES.values():
        assert sentence and TOKEN not in sentence


# ---------------------------------------------------------------- reply buttons (BW-94)

SLOTS = ["11 AM – 3 PM", "3 – 6 PM", "6 – 9 PM"]


def test_send_with_buttons_posts_an_interactive_message():
    requests = []

    wamid = channel(ok, requests).send_text(LEAD, "When should we call?", buttons=SLOTS)

    assert wamid == WAMID
    [request] = requests
    assert json.loads(request.content) == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": LEAD,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": "When should we call?"},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": "button-1", "title": "11 AM – 3 PM"}},
                    {"type": "reply", "reply": {"id": "button-2", "title": "3 – 6 PM"}},
                    {"type": "reply", "reply": {"id": "button-3", "title": "6 – 9 PM"}},
                ]
            },
        },
    }


def test_send_with_no_buttons_is_plain_text():
    requests = []

    channel(ok, requests).send_text(LEAD, "Hello", buttons=[])

    [request] = requests
    assert json.loads(request.content)["type"] == "text"


def test_buttons_on_a_body_over_1024_characters_are_refused_before_sending():
    requests = []

    with pytest.raises(ChannelError) as error:
        channel(ok, requests).send_text(LEAD, "x" * 1025, buttons=SLOTS)

    assert error.value.reason == "too_long_for_buttons"
    assert requests == []
    channel(ok, requests).send_text(LEAD, "x" * 1024, buttons=SLOTS)
    assert len(requests) == 1


def test_window_closed_applies_to_buttons_too():
    with pytest.raises(ChannelError) as error:
        channel(meta_error(131047)).send_text(LEAD, "Pick one", buttons=SLOTS)
    assert error.value.reason == "window_closed"
