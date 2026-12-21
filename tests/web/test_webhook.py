"""Meta's WhatsApp webhook, driven with recorded payloads signed the way Meta signs them."""

import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from world import (
    DEBOUNCE,
    START,
    WHATSAPP_APP_SECRET,
    WHATSAPP_VERIFY_TOKEN,
    World,
    result,
)

from wingman_leads.core.worker import NON_TEXT
from wingman_leads.db.models import Draft, Lead, Message

PAYLOADS = Path(__file__).parent / "payloads"
URL = "/webhooks/whatsapp"
LEAD = "919812345678"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, whatsapp=True)  # not logged in: Meta has no session
    yield w
    w.engine.dispose()


def payload(name: str) -> dict:
    return json.loads((PAYLOADS / f"{name}.json").read_text())


def signature(body: bytes, secret: str = WHATSAPP_APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def deliver(world: World, data: dict | bytes, *, sign: bool = True, headers=None):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    all_headers = {"Content-Type": "application/json"}
    if sign:
        all_headers["X-Hub-Signature-256"] = signature(body)
    all_headers.update(headers or {})
    return world.client.post(URL, content=body, headers=all_headers)


def count(world: World, model) -> int:
    with world.factory() as session:
        return session.scalar(select(func.count()).select_from(model))


def inbound(world: World) -> list[Message]:
    with world.factory() as session:
        return list(
            session.scalars(select(Message).where(Message.direction == "in").order_by(Message.id))
        )


def the_lead(world: World) -> Lead:
    with world.factory() as session:
        return session.scalars(select(Lead)).one()


# ---------------------------------------------------------------- handshake


def test_handshake_answers_the_challenge(world):
    response = world.client.get(
        URL,
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": WHATSAPP_VERIFY_TOKEN,
            "hub.challenge": "1158201444",
        },
    )

    assert response.status_code == 200
    assert response.text == "1158201444"
    assert response.headers["content-type"].startswith("text/plain")


@pytest.mark.parametrize(
    "params",
    [
        {"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "1"},
        {"hub.mode": "subscribe", "hub.challenge": "1"},
        {
            "hub.mode": "unsubscribe",
            "hub.verify_token": WHATSAPP_VERIFY_TOKEN,
            "hub.challenge": "1",
        },
        {"hub.mode": "subscribe", "hub.verify_token": WHATSAPP_VERIFY_TOKEN},
        {},
    ],
)
def test_handshake_refused(world, params):
    response = world.client.get(URL, params=params)

    assert response.status_code == 403
    assert WHATSAPP_VERIFY_TOKEN not in response.text


# ---------------------------------------------------------------- signatures


def test_unsigned_delivery_is_refused(world, caplog):
    with caplog.at_level(logging.WARNING):
        response = deliver(world, payload("text"), sign=False)

    assert response.status_code == 403
    assert count(world, Message) == 0
    assert "signature" in caplog.text
    assert "Saturday mixer" not in caplog.text


def test_wrongly_signed_delivery_is_refused(world, caplog):
    body = json.dumps(payload("text")).encode()
    with caplog.at_level(logging.WARNING):
        response = deliver(
            world, body, sign=False, headers={"X-Hub-Signature-256": signature(body, "not-it")}
        )

    assert response.status_code == 403
    assert count(world, Message) == 0
    assert "Saturday mixer" not in caplog.text
    assert WHATSAPP_APP_SECRET not in caplog.text


def test_tampered_delivery_is_refused(world):
    body = json.dumps(payload("text")).encode()
    tampered = body.replace(b"Saturday mixer", b"Saturday MIXER")

    response = deliver(
        world, tampered, sign=False, headers={"X-Hub-Signature-256": signature(body)}
    )

    assert response.status_code == 403
    assert count(world, Message) == 0


@pytest.mark.parametrize("header", ["sha256=", "sha1=abc", "deadbeef", "sha256=zz"])
def test_malformed_signature_is_refused(world, header):
    response = deliver(world, payload("text"), sign=False, headers={"X-Hub-Signature-256": header})

    assert response.status_code == 403


def test_signed_but_not_json_is_a_bad_request(world):
    response = deliver(world, b"not json at all")

    assert response.status_code == 400
    assert count(world, Message) == 0


def test_oversized_body_is_refused_before_reading_it(world):
    response = deliver(world, b"{" + b" " * (1024 * 1024 + 1) + b"}")

    assert response.status_code == 413


# ---------------------------------------------------------------- messages


def test_text_creates_a_lead_and_schedules_a_draft(world):
    response = deliver(world, payload("text"))

    assert response.status_code == 200
    lead = the_lead(world)
    assert lead.channel == "whatsapp_cloud"
    assert lead.external_id == LEAD
    assert lead.display_name == "Asha"
    assert lead.source == "live"
    [message] = inbound(world)
    assert message.external_id == "wamid.HBgMOTE5ODEyMzQ1Njc4FQIAEhggQTFBMDAx"
    assert message.kind == "text"
    assert message.body == "How much is the Saturday mixer?"
    # Meta's own timestamp, not the time the webhook arrived.
    assert message.created_at == START
    assert lead.draft_due_at == START + timedelta(seconds=DEBOUNCE)

    [draft_id] = world.draft(result())
    with world.factory() as session:
        assert session.get(Draft, draft_id).lead_id == lead.id


def test_reply_to_a_whatsapp_lead_goes_out_on_its_channel(world):
    deliver(world, payload("text"))
    [draft_id] = world.draft(result())
    world.login()

    response = world.client.post(f"/drafts/{draft_id}/send")

    assert response.status_code == 303
    assert world.channel.sent == [(LEAD, result().reply)]


def test_a_burst_becomes_one_draft(world):
    deliver(world, payload("text"))
    world.clock.at = START + timedelta(seconds=5)  # the second one's own timestamp
    deliver(world, payload("text_second"))

    assert len(inbound(world)) == 2
    assert len(world.draft(result())) == 1


def test_a_repeat_delivery_changes_nothing(world):
    assert deliver(world, payload("text")).status_code == 200
    before = the_lead(world).draft_due_at

    assert deliver(world, payload("text")).status_code == 200

    assert len(inbound(world)) == 1
    assert the_lead(world).draft_due_at == before


def test_several_messages_in_one_delivery(world):
    data = payload("text")
    second = payload("text_second")["entry"][0]["changes"][0]["value"]["messages"][0]
    data["entry"][0]["changes"][0]["value"]["messages"].append(second)

    deliver(world, data)

    assert [m.body for m in inbound(world)] == [
        "How much is the Saturday mixer?",
        "And is there parking?",
    ]


def test_image_goes_to_a_person(world):
    deliver(world, payload("image"))

    [message] = inbound(world)
    assert message.kind == "other"
    assert message.body == "[image]"
    [draft_id] = world.draft()
    draft = world.draft_row(draft_id)
    assert draft.needs_human and draft.needs_human_reason == NON_TEXT


@pytest.mark.parametrize(
    ("name", "body"),
    [("button_reply", "Yes, book me"), ("list_reply", "Saturday Mixer")],
)
def test_button_and_list_replies_keep_their_text(world, name, body):
    deliver(world, payload(name))

    [message] = inbound(world)
    assert message.kind == "text"
    assert message.body == body


@pytest.mark.parametrize(
    ("name", "label"), [("reaction", "[reaction]"), ("unsupported", "[unsupported]")]
)
def test_other_types_are_labelled(world, name, label):
    deliver(world, payload(name))

    [message] = inbound(world)
    assert message.kind == "other"
    assert message.body == label


@pytest.mark.parametrize(
    "type_", ["audio", "video", "document", "sticker", "location", "contacts", "button"]
)
def test_every_other_type_is_stored_for_a_person(world, type_):
    data = payload("text")
    message = data["entry"][0]["changes"][0]["value"]["messages"][0]
    del message["text"]
    message["type"] = type_
    if type_ == "button":  # a template's quick-reply button keeps its text
        message["button"] = {"payload": "yes", "text": "Yes please"}

    deliver(world, data)

    [stored] = inbound(world)
    if type_ == "button":
        assert (stored.kind, stored.body) == ("text", "Yes please")
    else:
        assert (stored.kind, stored.body) == ("other", f"[{type_}]")


def test_message_for_another_number_is_ignored(world, caplog):
    data = payload("text")
    data["entry"][0]["changes"][0]["value"]["metadata"]["phone_number_id"] = "999"

    with caplog.at_level(logging.INFO):
        response = deliver(world, data)

    assert response.status_code == 200
    assert count(world, Message) == 0 and count(world, Lead) == 0
    assert "another phone number" in caplog.text


def test_status_only_delivery_changes_nothing(world):
    response = deliver(world, payload("status"))

    assert response.status_code == 200
    assert count(world, Message) == 0 and count(world, Lead) == 0


def test_other_fields_and_objects_are_accepted_and_ignored(world):
    data = payload("text")
    data["entry"][0]["changes"][0]["field"] = "account_update"
    assert deliver(world, data).status_code == 200

    data = payload("text")
    data["object"] = "page"
    assert deliver(world, data).status_code == 200

    assert count(world, Message) == 0


def test_missing_or_bad_timestamp_uses_the_arrival_time(world):
    data = payload("text")
    data["entry"][0]["changes"][0]["value"]["messages"][0]["timestamp"] = "soon"
    world.clock.at = datetime(2026, 12, 16, 11, 0, tzinfo=UTC)

    deliver(world, data)

    [message] = inbound(world)
    assert message.created_at == world.clock.at


def test_a_message_without_sender_or_id_is_skipped(world):
    data = payload("text")
    messages = data["entry"][0]["changes"][0]["value"]["messages"]
    good = payload("text_second")["entry"][0]["changes"][0]["value"]["messages"][0]
    del messages[0]["from"]
    messages.append(good)

    assert deliver(world, data).status_code == 200

    assert [m.body for m in inbound(world)] == ["And is there parking?"]


def test_storage_error_asks_meta_to_retry_and_stores_nothing(world, monkeypatch):
    data = payload("text")
    second = payload("text_second")["entry"][0]["changes"][0]["value"]["messages"][0]
    data["entry"][0]["changes"][0]["value"]["messages"].append(second)
    real = world.core.receive_inbound
    calls = []

    def flaky(session, **kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            raise RuntimeError("database went away")
        return real(session, **kwargs)

    monkeypatch.setattr(world.core, "receive_inbound", flaky)

    response = deliver(world, data)

    assert response.status_code == 500
    assert count(world, Message) == 0  # the first message was rolled back with the second

    monkeypatch.setattr(world.core, "receive_inbound", real)
    assert deliver(world, data).status_code == 200  # Meta's retry
    assert len(inbound(world)) == 2


def test_message_text_and_phone_numbers_stay_out_of_the_logs(world, caplog):
    with caplog.at_level(logging.DEBUG):
        deliver(world, payload("text"))

    assert "Saturday mixer" not in caplog.text
    assert LEAD not in caplog.text


# ---------------------------------------------------------------- reachability


def test_webhook_is_public_but_nothing_else_is(world):
    assert world.client.get(URL, params={"hub.mode": "subscribe"}).status_code == 403
    for path in ("/", "/leads/1", "/settings", "/knowledge"):
        response = world.client.get(path)
        assert response.status_code == 303 and response.headers["location"] == "/login"


def test_no_webhook_without_whatsapp_settings(tmp_path):
    w = World(tmp_path)
    try:
        assert w.client.get(URL).status_code == 404
        assert deliver(w, payload("text")).status_code == 404
    finally:
        w.engine.dispose()


# ---------------------------------------------------------------- delivery statuses (BW-31)


def status_payload(wamid: str, value: str, seconds: int, errors: list | None = None) -> dict:
    data = payload("status")
    report = data["entry"][0]["changes"][0]["value"]["statuses"][0]
    report.update(id=wamid, status=value, timestamp=str(int(START.timestamp()) + seconds))
    if errors is not None:
        report["errors"] = errors
        report.pop("conversation", None)
        report.pop("pricing", None)
    return data


UNDELIVERABLE = [
    {
        "code": 131026,
        "title": "Message undeliverable",
        "message": "Message undeliverable",
        "error_data": {"details": "Message Undeliverable."},
    }
]


@pytest.fixture
def replied(world):
    """Asha wrote on WhatsApp and the owner's reply went out as wamid.out-1."""
    deliver(world, payload("text"))
    [draft_id] = world.draft(result())
    world.login()
    assert world.client.post(f"/drafts/{draft_id}/send").status_code == 303
    world.notifier.sent.clear()  # the worker's "a reply needs you" for the draft
    return the_lead(world).id


def outbound(world: World) -> Message:
    with world.factory() as session:
        return session.scalars(select(Message).where(Message.direction == "out")).one()


def test_a_reply_starts_as_sent(world, replied):
    message = outbound(world)
    assert message.external_id == "wamid.out-1"
    assert message.delivery_status == "sent"


def test_statuses_in_order(world, replied):
    for value, seconds in (("sent", 1), ("delivered", 2), ("read", 9)):
        assert deliver(world, status_payload("wamid.out-1", value, seconds)).status_code == 200

    message = outbound(world)
    assert message.delivery_status == "read"
    assert message.delivery_status_at == START + timedelta(seconds=9)


def test_statuses_out_of_order(world, replied):
    for value, seconds in (("read", 9), ("sent", 1), ("delivered", 2)):
        deliver(world, status_payload("wamid.out-1", value, seconds))

    assert outbound(world).delivery_status == "read"


def test_failure_after_delivered_tells_the_owner_and_waits_again(world, replied):
    deliver(world, status_payload("wamid.out-1", "delivered", 2))

    response = deliver(world, status_payload("wamid.out-1", "failed", 5, UNDELIVERABLE))

    assert response.status_code == 200
    message = outbound(world)
    assert message.delivery_status == "failed"
    assert message.delivery_error_code == 131026
    assert message.delivery_error == "Message undeliverable"
    # The owner is told, by name, with a link to the lead.
    [(title, body, url)] = world.notifier.sent
    assert "Asha" in body and LEAD not in body and "Message undeliverable" not in body
    assert url.endswith(f"/leads/{replied}")
    # The lead is waiting again, with why, and an empty box to write in.
    queue = world.client.get("/").text
    assert "Asha" in queue
    page = world.client.get(f"/leads/{replied}").text
    assert "Your reply didn&#39;t reach Asha." in page
    assert "can&#39;t receive the message" in page
    assert f'action="/leads/{replied}/reply"' in page


def test_a_repeated_failure_is_reported_once(world, replied):
    deliver(world, status_payload("wamid.out-1", "failed", 5, UNDELIVERABLE))
    deliver(world, status_payload("wamid.out-1", "failed", 5, UNDELIVERABLE))

    assert len(world.notifier.sent) == 1
    with world.factory() as session:
        assert (
            session.scalar(select(func.count()).select_from(Draft).where(Draft.status == "pending"))
            == 1
        )


def test_status_for_an_unknown_message_changes_nothing(world, replied):
    response = deliver(world, status_payload("wamid.sent-elsewhere", "failed", 5, UNDELIVERABLE))

    assert response.status_code == 200
    assert outbound(world).delivery_status == "sent"
    assert world.notifier.sent == []


def test_status_for_another_number_is_ignored(world, replied):
    data = status_payload("wamid.out-1", "read", 9)
    data["entry"][0]["changes"][0]["value"]["metadata"]["phone_number_id"] = "999"

    deliver(world, data)

    assert outbound(world).delivery_status == "sent"


def test_a_failed_notification_still_stores_the_status(world, replied, monkeypatch):
    def broken(*args):
        raise RuntimeError("ntfy down")

    monkeypatch.setattr(world.notifier, "notify", broken)

    response = deliver(world, status_payload("wamid.out-1", "failed", 5, UNDELIVERABLE))

    assert response.status_code == 200
    assert outbound(world).delivery_status == "failed"


def test_lead_page_shows_delivery_quietly(world, replied):
    deliver(world, status_payload("wamid.out-1", "read", 9))

    page = world.client.get(f"/leads/{replied}").text

    assert 'class="delivery delivery-read"' in page
    assert 'aria-label="Read"' in page


def test_lead_page_shows_why_a_message_failed(world, replied):
    deliver(world, status_payload("wamid.out-1", "failed", 5, UNDELIVERABLE))

    page = world.client.get(f"/leads/{replied}").text

    assert 'class="delivery delivery-failed"' in page
    assert "Not delivered" in page


def test_a_failure_reported_before_the_send_is_stored_still_reopens_the_lead(world):
    deliver(world, payload("text"))
    [draft_id] = world.draft(result())
    world.notifier.sent.clear()
    # Meta's failure arrives before the sending transaction has stored wamid.out-1.
    deliver(world, status_payload("wamid.out-1", "failed", 5, UNDELIVERABLE))
    world.login()
    world.client.post(f"/drafts/{draft_id}/send")
    assert outbound(world).delivery_status == "sent"

    world.worker_pass()

    assert outbound(world).delivery_status == "failed"
    [(_, body, _)] = world.notifier.sent
    assert "Asha" in body
    assert (
        "Your reply didn&#39;t reach Asha." in world.client.get(f"/leads/{the_lead(world).id}").text
    )


def test_a_late_failure_after_a_delivered_replacement_does_not_reopen(world, replied):
    world.client.post(f"/leads/{replied}/reply", data={"text": "Sorry, ₹1500 it is."})
    deliver(world, status_payload("wamid.out-2", "delivered", 3))

    deliver(world, status_payload("wamid.out-1", "failed", 5, UNDELIVERABLE))

    assert world.notifier.sent == []
    with world.factory() as session:
        assert (
            session.scalar(select(func.count()).select_from(Draft).where(Draft.status == "pending"))
            == 0
        )
