"""Submitting a template draft to Meta (BW-70), against recorded Graph API responses."""

import json
import logging

import httpx
import pytest

from wingman_leads.channels.whatsapp_templates import (
    FETCH_FAILURES,
    MetaTemplates,
    TemplateSubmitError,
)

TOKEN = "EAAG-secret-system-user-token"
WABA = "102290129340398"
PAYLOAD = {
    "name": "event_thank_you",
    "language": "en",
    "category": "MARKETING",
    "components": [
        {"type": "BODY", "text": "Hi {{1}}, thanks!", "example": {"body_text": [["Asha"]]}}
    ],
}


def client(handler, requests: list) -> MetaTemplates:
    def recording(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    return MetaTemplates(
        TOKEN, WABA, version="v23.0", client=httpx.Client(transport=httpx.MockTransport(recording))
    )


def test_submitting_creates_the_template_and_returns_metas_id():
    requests = []
    meta = client(
        lambda r: httpx.Response(
            200, json={"id": "594425479261596", "status": "PENDING", "category": "MARKETING"}
        ),
        requests,
    )

    submitted = meta.create(PAYLOAD)

    assert submitted.meta_id == "594425479261596"
    assert submitted.status == "pending"
    assert submitted.category == "marketing"
    request = requests[0]
    assert request.method == "POST"
    assert str(request.url) == f"https://graph.facebook.com/v23.0/{WABA}/message_templates"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert json.loads(request.content) == PAYLOAD


def test_resubmitting_edits_the_rejected_template_in_place():
    requests = []
    meta = client(lambda r: httpx.Response(200, json={"success": True}), requests)

    submitted = meta.update("594425479261596", PAYLOAD)

    assert submitted.meta_id == "594425479261596"
    assert submitted.status == "pending"
    assert str(requests[0].url) == "https://graph.facebook.com/v23.0/594425479261596"
    assert json.loads(requests[0].content) == {
        "category": "MARKETING",
        "components": PAYLOAD["components"],
    }


def test_metas_own_reason_for_refusing_is_kept_for_the_owner(caplog):
    error = {
        "error": {
            "message": "Invalid parameter",
            "type": "OAuthException",
            "code": 100,
            "error_subcode": 2388024,
            "error_user_title": "Content in this language already exists",
            "error_user_msg": "There is already English (US) content for this template.",
            "fbtrace_id": "AbC",
        }
    }
    meta = client(lambda r: httpx.Response(400, json=error), [])

    with caplog.at_level(logging.WARNING), pytest.raises(TemplateSubmitError) as raised:
        meta.create(PAYLOAD)

    assert str(raised.value) == (
        "Content in this language already exists: "
        "There is already English (US) content for this template."
    )
    assert TOKEN not in caplog.text


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (401, {"error": {"code": 190}}, "token"),
        (429, {"error": {"code": 4}}, "rate_limited"),
        (500, {}, "unreachable"),
    ],
)
def test_other_failures_are_wingmans_sentences(status, body, reason):
    meta = client(lambda r: httpx.Response(status, json=body), [])

    with pytest.raises(TemplateSubmitError) as raised:
        meta.create(PAYLOAD)

    assert str(raised.value) == FETCH_FAILURES[reason]


def test_unreachable_and_answers_without_an_id():
    def down(request):
        raise httpx.ConnectError("down")

    with pytest.raises(TemplateSubmitError) as raised:
        client(down, []).create(PAYLOAD)
    assert str(raised.value) == FETCH_FAILURES["unreachable"]

    with pytest.raises(TemplateSubmitError):
        client(lambda r: httpx.Response(200, json={"status": "PENDING"}), []).create(PAYLOAD)
