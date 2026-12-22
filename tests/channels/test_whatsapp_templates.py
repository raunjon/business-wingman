"""Reading the account's message templates from Meta's Graph API (BW-65), against recorded
responses."""

import logging

import httpx
import pytest

from wingman_leads.channels import whatsapp_templates
from wingman_leads.channels.whatsapp_templates import (
    FETCH_FAILURES,
    MetaTemplates,
    TemplatesFetchError,
    template_from_graph,
)

TOKEN = "EAAG-secret-system-user-token"
WABA = "102290129340398"
BASE = f"https://graph.facebook.com/v23.0/{WABA}/message_templates"

TICKET = {
    "name": "ticket_confirmation",
    "parameter_format": "POSITIONAL",
    "components": [
        {
            "type": "HEADER",
            "format": "TEXT",
            "text": "Your ticket for {{1}}",
            "example": {"header_text": ["Saturday Mixer"]},
        },
        {
            "type": "BODY",
            "text": "You're in, {{1}}! {{2}} at {{3}}.",
            "example": {"body_text": [["Asha", "Sat 19 Dec", "The Lantern Room"]]},
        },
        {"type": "FOOTER", "text": "EventCo"},
        {
            "type": "BUTTONS",
            "buttons": [
                {
                    "type": "URL",
                    "text": "View ticket",
                    "url": "https://eventco.example.com/t/{{1}}",
                    "example": ["https://eventco.example.com/t/T-4821"],
                },
                {"type": "QUICK_REPLY", "text": "Thanks!"},
                {"type": "PHONE_NUMBER", "text": "Call us", "phone_number": "+919810000000"},
            ],
        },
    ],
    "language": "en",
    "status": "APPROVED",
    "category": "UTILITY",
    "id": "901100000000003",
}

NAMED = {
    "name": "hello_named",
    "parameter_format": "NAMED",
    "components": [
        {
            "type": "HEADER",
            "format": "TEXT",
            "text": "Hello {{first_name}}",
            "example": {
                "header_text_named_params": [{"param_name": "first_name", "example": "Asha"}]
            },
        },
        {
            "type": "BODY",
            "text": "Hi {{first_name}}, your order {{order_id}} is ready.",
            "example": {
                "body_text_named_params": [
                    {"param_name": "first_name", "example": "Asha"},
                    {"param_name": "order_id", "example": "SC-1042"},
                ]
            },
        },
    ],
    "language": "en_US",
    "status": "PENDING",
    "category": "MARKETING",
    "id": "901100000000010",
}

IMAGE = {
    "name": "promo_image",
    "components": [
        {
            "type": "HEADER",
            "format": "IMAGE",
            "example": {"header_handle": ["https://scontent.whatsapp.net/v/abc"]},
        },
        {"type": "BODY", "text": "Our new menu is out."},
    ],
    "language": "hi",
    "status": "REJECTED",
    "category": "MARKETING",
    "id": "901100000000011",
}


def simple(name: str, status: str, category: str = "UTILITY") -> dict:
    return {
        "name": name,
        "components": [{"type": "BODY", "text": f"{name} text"}],
        "language": "en",
        "status": status,
        "category": category,
        "id": f"id-{name}",
    }


def reader(handler, requests: list | None = None) -> MetaTemplates:
    def recording(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        return handler(request)

    client = httpx.Client(transport=httpx.MockTransport(recording))
    return MetaTemplates(TOKEN, WABA, version="v23.0", client=client)


def pages(*bodies: dict):
    """Serve `bodies` in turn, each linking to the next through paging.next."""

    def handler(request: httpx.Request) -> httpx.Response:
        index = int(request.url.params.get("after", "0"))
        body = dict(bodies[index])
        if index + 1 < len(bodies):
            body["paging"] = {
                "cursors": {"before": "b", "after": str(index + 1)},
                "next": f"{BASE}?limit=100&after={index + 1}",
            }
        return httpx.Response(200, json=body)

    return handler


def test_reads_every_page_with_the_token_in_the_header_only():
    requests: list[httpx.Request] = []
    fetched = reader(pages({"data": [TICKET, NAMED]}, {"data": [IMAGE]}), requests).fetch()

    assert [t.name for t in fetched.templates] == [
        "ticket_confirmation",
        "hello_named",
        "promo_image",
    ]
    assert fetched.skipped == []
    assert len(requests) == 2
    first = requests[0]
    assert str(first.url).startswith(BASE)
    assert first.url.params["limit"] == "100"
    assert "components" in first.url.params["fields"]
    for request in requests:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert TOKEN not in str(request.url)


def test_a_positional_template_with_header_body_footer_and_buttons():
    t = template_from_graph(TICKET)

    assert (t.name, t.language, t.status, t.category, t.meta_id) == (
        "ticket_confirmation",
        "en",
        "approved",
        "utility",
        "901100000000003",
    )
    assert (t.header_format, t.header, t.footer) == ("text", "Your ticket for {{1}}", "EventCo")
    assert t.body == "You're in, {{1}}! {{2}} at {{3}}."
    assert [(b.type, b.text, b.url, b.phone_number) for b in t.buttons] == [
        ("url", "View ticket", "https://eventco.example.com/t/{{1}}", None),
        ("quick_reply", "Thanks!", None, None),
        ("phone_number", "Call us", None, "+919810000000"),
    ]
    assert [(v.part, v.key, v.example, v.source) for v in t.variables] == [
        ("header", "1", "Saturday Mixer", None),
        ("body", "1", "Asha", None),
        ("body", "2", "Sat 19 Dec", None),
        ("body", "3", "The Lantern Room", None),
        # The example is the whole URL; the variable's value is the part after the fixed prefix.
        ("button 1", "1", "T-4821", None),
    ]
    assert t.purpose is None


def test_named_parameters_keep_their_names_and_examples():
    t = template_from_graph(NAMED)

    assert t.language == "en_US"
    assert (t.status, t.category) == ("pending", "marketing")
    assert [(v.part, v.key, v.example) for v in t.variables] == [
        ("header", "first_name", "Asha"),
        ("body", "first_name", "Asha"),
        ("body", "order_id", "SC-1042"),
    ]


def test_a_media_header_has_its_format_and_no_text():
    t = template_from_graph(IMAGE)

    assert (t.header_format, t.header, t.status) == ("image", "", "rejected")
    assert t.variables == []


@pytest.mark.parametrize(
    ("meta", "ours"),
    [
        ("APPROVED", "approved"),
        ("PENDING", "pending"),
        ("IN_APPEAL", "pending"),
        ("REJECTED", "rejected"),
        ("PAUSED", "paused"),
        ("DISABLED", "disabled"),
        ("PENDING_DELETION", "disabled"),
        ("ARCHIVED", "disabled"),
        ("LIMIT_EXCEEDED", "disabled"),
        ("SOMETHING_NEW", "disabled"),
    ],
)
def test_every_meta_status_maps_to_one_of_ours(meta, ours):
    assert template_from_graph(simple("t", meta)).status == ours


@pytest.mark.parametrize("category", ["MARKETING", "UTILITY", "AUTHENTICATION"])
def test_every_category(category):
    assert template_from_graph(simple("t", "APPROVED", category)).category == category.lower()


def test_a_template_wingman_cannot_read_is_skipped_and_named(caplog):
    broken = simple("odd_one", "APPROVED", "SOMETHING_ELSE")
    no_body = {**simple("no_body", "APPROVED"), "components": []}

    with caplog.at_level(logging.WARNING):
        fetched = reader(pages({"data": [broken, TICKET, no_body]})).fetch()

    assert [t.name for t in fetched.templates] == ["ticket_confirmation"]
    assert fetched.skipped == ["odd_one (en)", "no_body (en)"]


def test_a_next_link_to_another_host_is_not_followed():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [TICKET], "paging": {"next": "https://evil.example.com/steal?after=1"}},
        )

    fetched = reader(handler, requests).fetch()

    assert len(requests) == 1
    assert [t.name for t in fetched.templates] == ["ticket_confirmation"]
    # The rest of the list was never read.
    assert not fetched.complete


def test_reading_every_page_is_a_complete_list():
    fetched = reader(pages({"data": [TICKET]}, {"data": [IMAGE]})).fetch()

    assert fetched.complete


def test_stopping_at_the_page_limit_is_not_a_complete_list(monkeypatch):
    monkeypatch.setattr(whatsapp_templates, "MAX_PAGES", 2)
    requests: list[httpx.Request] = []

    fetched = reader(
        pages({"data": [TICKET]}, {"data": [NAMED]}, {"data": [IMAGE]}), requests
    ).fetch()

    assert len(requests) == 2
    assert not fetched.complete


@pytest.mark.parametrize(
    ("status", "code", "reason"),
    [
        (401, 190, "token"),
        (403, 200, "token"),
        (400, 100, "refused"),
        (429, 4, "rate_limited"),
        (500, 1, "unreachable"),
    ],
)
def test_a_refusal_becomes_a_sentence_without_the_token(status, code, reason, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status, json={"error": {"message": f"bad {TOKEN}", "code": code, "fbtrace_id": "X"}}
        )

    with caplog.at_level(logging.WARNING), pytest.raises(TemplatesFetchError) as raised:
        reader(handler).fetch()

    assert raised.value.reason == reason
    assert str(raised.value) == FETCH_FAILURES[reason]
    assert TOKEN not in caplog.text


def test_unreachable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with pytest.raises(TemplatesFetchError) as raised:
        reader(handler).fetch()

    assert raised.value.reason == "unreachable"


def test_a_body_that_is_not_a_template_list_is_unreachable():
    with pytest.raises(TemplatesFetchError) as raised:
        reader(lambda r: httpx.Response(200, json={"oops": 1})).fetch()

    assert raised.value.reason == "unreachable"
