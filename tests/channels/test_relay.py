"""The relay channel: Wingman hands replies to the business's own system, which delivers them."""

import hashlib
import hmac
import json
import logging
from datetime import timedelta

import httpx
import pytest

from wingman_leads.channels.base import SEND_FAILURES, UNKNOWN_OUTCOMES, ChannelError, SendContext
from wingman_leads.channels.relay import RelayChannel, verify_signature
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.db.models import Message

URL = "https://operator.example.com/wingman/send"
SECRET = "relay-secret-0123456789abcdef0123456789"
LEAD = "919812345678"
CONTEXT = SendContext(lead_id=7, draft_id=3, idempotency_key="k-123")


def accepted(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"message_id": "wamid.relayed-1"})


def relay(handler, requests: list | None = None, clock=lambda: 1_766_300_000) -> RelayChannel:
    def recording(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        return handler(request)

    client = httpx.Client(transport=httpx.MockTransport(recording))
    return RelayChannel(URL, SECRET, client=client, clock=clock)


def test_posts_the_reply_signed_and_returns_the_systems_id():
    requests: list[httpx.Request] = []

    message_id = relay(accepted, requests).send_text(LEAD, "Hello Asha", context=CONTEXT)

    assert message_id == "wamid.relayed-1"
    [request] = requests
    assert str(request.url) == URL
    assert json.loads(request.content) == {
        "lead": {"external_id": LEAD, "wingman_id": 7},
        "text": "Hello Asha",
        "draft_id": 3,
        "idempotency_key": "k-123",
    }
    assert request.headers["Idempotency-Key"] == "k-123"
    timestamp = request.headers["X-Wingman-Timestamp"]
    assert timestamp == "1766300000"
    expected = hmac.new(
        SECRET.encode(), f"{timestamp}.".encode() + request.content, hashlib.sha256
    ).hexdigest()
    assert request.headers["X-Wingman-Signature-256"] == f"sha256={expected}"


def test_the_signature_helper_verifies_and_refuses_replays():
    requests: list[httpx.Request] = []
    relay(accepted, requests).send_text(LEAD, "Hello", context=CONTEXT)
    [request] = requests
    headers = request.headers

    def check(body=request.content, now=1_766_300_010, secret=SECRET):
        return verify_signature(
            secret,
            body,
            headers["X-Wingman-Timestamp"],
            headers["X-Wingman-Signature-256"],
            now=now,
        )

    assert check()
    assert not check(body=request.content + b" ")
    assert not check(secret="another-secret")
    assert not check(now=1_766_300_000 + 301)  # older than five minutes: a replay


@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (lambda r: httpx.Response(500), "relay_unreachable"),
        (lambda r: httpx.Response(503, json={"message_id": "x"}), "relay_unreachable"),
        (lambda r: httpx.Response(422, json={"error": "bad"}), "relay_refused"),
        (lambda r: httpx.Response(401), "relay_refused"),
        (lambda r: httpx.Response(200, json={}), "relay_unclear"),
        (lambda r: httpx.Response(200, json={"message_id": ""}), "relay_unclear"),
        (lambda r: httpx.Response(200, content=b"ok"), "relay_unclear"),
    ],
)
def test_answers_that_arent_an_accepted_id_raise_a_channel_error(handler, reason):
    with pytest.raises(ChannelError) as caught:
        relay(handler).send_text(LEAD, "Hello", context=CONTEXT)
    assert caught.value.reason == reason
    assert str(caught.value) == SEND_FAILURES[reason]


def test_connect_error_is_unreachable_and_safe_to_retry():
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ChannelError) as caught:
        relay(refuse).send_text(LEAD, "Hello", context=CONTEXT)
    assert caught.value.reason == "relay_unreachable"
    assert "relay_unreachable" not in UNKNOWN_OUTCOMES


def test_timeout_is_an_unknown_outcome():
    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ChannelError) as caught:
        relay(slow).send_text(LEAD, "Hello", context=CONTEXT)
    assert caught.value.reason == "relay_timeout"
    assert {"relay_timeout", "relay_unclear"} <= UNKNOWN_OUTCOMES


def test_unconfigured_relay_refuses_without_calling_anything():
    with pytest.raises(ChannelError) as caught:
        RelayChannel(None, None).send_text(LEAD, "Hello", context=CONTEXT)
    assert caught.value.reason == "no_relay"


def test_nothing_secret_or_private_is_logged(caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ChannelError):
        relay(lambda r: httpx.Response(500, text="Hello Asha echoed")).send_text(
            LEAD, "Hello Asha", context=CONTEXT
        )
    assert "Hello Asha" not in caplog.text
    assert LEAD not in caplog.text
    assert SECRET not in caplog.text


# ---------------------------------------------------------------- through the core


@pytest.fixture
def cloud_requests():
    return []


def core_with(relay_channel, cloud=None):
    channels = {"simulator": SimulatorChannel(), "relay": relay_channel}
    if cloud is not None:
        channels["whatsapp_cloud"] = cloud
    return MessagingCore(channels, lambda: 20)


class Refusing:
    """A channel that must never be used."""

    def __init__(self, name):
        self.name = name

    def send_text(self, to, text, **_):
        raise AssertionError(f"{self.name} must not be used for this lead")


def inbound(core, session, channel, now, lead=LEAD, n=1):
    return core.receive_inbound(
        session,
        channel=channel,
        external_lead_id=lead,
        external_message_id=f"{channel}-in-{n}",
        kind="text",
        body="How much?",
        received_at=now,
    )


def test_a_relay_lead_is_answered_through_the_relay_only(session, now):
    requests: list[httpx.Request] = []
    core = core_with(relay(accepted, requests), cloud=Refusing("whatsapp_cloud"))
    lead_id = inbound(core, session, "relay", now).lead_id

    message_id = core.send_text(
        session, lead_id=lead_id, text="₹1500", sender="owner", now=now, draft_id=None
    )

    message = session.get(Message, message_id)
    assert (message.channel, message.external_id) == ("relay", "wamid.relayed-1")
    assert message.delivery_status == "sent"
    assert len(requests) == 1


def test_a_cloud_lead_never_reaches_the_relay(session, now):
    sent = []

    class Cloud:
        name = "whatsapp_cloud"

        def send_text(self, to, text):
            sent.append(to)
            return "wamid.cloud-1"

    core = core_with(Refusing("relay"), cloud=Cloud())
    lead_id = inbound(core, session, "whatsapp_cloud", now).lead_id

    core.send_text(session, lead_id=lead_id, text="Hi", sender="owner", now=now)

    assert sent == [LEAD]


def test_a_failed_relay_send_stores_nothing(session, now):
    core = core_with(relay(lambda r: httpx.Response(502)))
    lead_id = inbound(core, session, "relay", now).lead_id

    with pytest.raises(ChannelError):
        core.send_text(session, lead_id=lead_id, text="Hi", sender="owner", now=now)

    assert session.query(Message).filter_by(direction="out").count() == 0


def test_the_window_is_enforced_before_the_relay_is_called(session, now):
    from wingman_leads.core.messaging import WindowClosed

    requests: list[httpx.Request] = []
    core = core_with(relay(accepted, requests))
    lead_id = inbound(core, session, "relay", now).lead_id

    with pytest.raises(WindowClosed):
        core.send_text(
            session, lead_id=lead_id, text="Hi", sender="owner", now=now + timedelta(hours=25)
        )
    assert requests == []


def make_draft(session, lead_id):
    from wingman_leads.db.models import Draft

    draft = Draft(
        lead_id=lead_id,
        reply="₹1500",
        model="m",
        prompt_version="p",
        knowledge_version="k",
        covers_up_to_message_id=0,
    )
    session.add(draft)
    session.flush()
    return draft.id


def keys_for(core, session, lead_id, now, sends):
    """The idempotency key the relay got for each (text, draft_id) send."""
    requests: list[httpx.Request] = []

    def unique(request):
        return httpx.Response(200, json={"message_id": f"wamid.{len(requests)}-{now}"})

    core.channels["relay"] = relay(unique, requests)
    keys = []
    for text, draft_id in sends:
        core.send_text(
            session, lead_id=lead_id, text=text, sender="owner", now=now, draft_id=draft_id
        )
        keys.append(json.loads(requests[-1].content)["idempotency_key"])
    return keys


def test_a_retried_send_carries_the_same_idempotency_key(session, now):
    core = core_with(relay(accepted))
    lead_id = inbound(core, session, "relay", now).lead_id
    draft, other = make_draft(session, lead_id), make_draft(session, lead_id)

    first, again, edited, other_draft = keys_for(
        core,
        session,
        lead_id,
        now,
        [
            ("₹1500", draft),
            ("₹1500", draft),
            ("₹1500, one drink included", draft),
            ("₹1500", other),
        ],
    )

    assert first == again
    assert len({first, edited, other_draft}) == 3


def test_a_new_lead_message_changes_the_key(session, now):
    core = core_with(relay(accepted))
    lead_id = inbound(core, session, "relay", now).lead_id
    [before] = keys_for(core, session, lead_id, now, [("Sure", None)])
    later = now + timedelta(minutes=1)
    inbound(core, session, "relay", later, n=2)
    [after] = keys_for(core, session, lead_id, later, [("Sure", None)])

    assert before != after


def honouring_keys(requests: list):
    """A receiver that follows the contract: a key it has seen answers the same id."""
    ids: dict[str, str] = {}

    def handler(request):
        requests.append(request)
        key = json.loads(request.content)["idempotency_key"]
        ids.setdefault(key, f"wamid.{len(ids) + 1}")
        return httpx.Response(200, json={"message_id": ids[key]})

    return handler


def test_a_repeat_the_system_recognises_stores_nothing_new(session, now):
    requests: list[httpx.Request] = []
    core = core_with(relay(honouring_keys(requests)))
    lead_id = inbound(core, session, "relay", now).lead_id

    first = core.send_text(session, lead_id=lead_id, text="Sure", sender="owner", now=now)
    again = core.send_text(session, lead_id=lead_id, text="Sure", sender="owner", now=now)

    assert again == first
    assert len(requests) == 2
    assert session.query(Message).filter_by(direction="out").count() == 1


def test_an_id_already_used_for_another_lead_is_unclear(session, now):
    core = core_with(relay(accepted))
    first = inbound(core, session, "relay", now, lead="lead-a").lead_id
    second = inbound(core, session, "relay", now, lead="lead-b", n=2).lead_id
    core.send_text(session, lead_id=first, text="Hi A", sender="owner", now=now)

    with pytest.raises(ChannelError) as caught:
        core.send_text(session, lead_id=second, text="Hi B", sender="owner", now=now)

    assert caught.value.reason == "relay_unclear"
    assert session.query(Message).filter_by(direction="out").count() == 1


def test_sending_again_after_a_failure_is_a_new_attempt(session, now):
    requests: list[httpx.Request] = []
    core = core_with(relay(honouring_keys(requests)))
    lead_id = inbound(core, session, "relay", now).lead_id
    first = core.send_text(session, lead_id=lead_id, text="Sure", sender="owner", now=now)
    session.get(Message, first).delivery_status = "failed"
    session.flush()

    again = core.send_text(session, lead_id=lead_id, text="Sure", sender="owner", now=now)

    keys = [json.loads(r.content)["idempotency_key"] for r in requests]
    assert keys[0] != keys[1]
    assert again != first


def test_a_failed_reply_answered_again_is_not_a_success(session, now):
    core = core_with(relay(accepted))
    lead_id = inbound(core, session, "relay", now).lead_id
    first = core.send_text(session, lead_id=lead_id, text="Sure", sender="owner", now=now)
    session.get(Message, first).delivery_status = "failed"
    session.flush()

    # A receiver that ignores the new key and answers the failed reply's id.
    with pytest.raises(ChannelError) as caught:
        core.send_text(session, lead_id=lead_id, text="Sure", sender="owner", now=now)

    assert caught.value.reason == "relay_unclear"


def test_buttons_travel_in_the_payload():
    requests: list[httpx.Request] = []

    relay(accepted, requests).send_text(
        LEAD, "When should we call?", context=CONTEXT, buttons=["Morning", "Evening"]
    )

    [request] = requests
    assert json.loads(request.content) == {
        "lead": {"external_id": LEAD, "wingman_id": 7},
        "text": "When should we call?",
        "buttons": ["Morning", "Evening"],
        "draft_id": 3,
        "idempotency_key": "k-123",
    }


def test_no_buttons_key_without_buttons():
    requests: list[httpx.Request] = []

    relay(accepted, requests).send_text(LEAD, "Hello", context=CONTEXT, buttons=[])

    [request] = requests
    assert "buttons" not in json.loads(request.content)
