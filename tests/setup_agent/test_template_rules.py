"""Meta's rules for a new template (BW-69): every draft is checked before the owner sees it, and
each broken rule comes back as one clear sentence."""

import pytest

from wingman_leads.setup_agent.drafts import Draft, check_draft, meta_payload


def draft(**fields) -> Draft:
    data = {
        "name": "booking_thank_you",
        "language": "en",
        "category": "utility",
        "category_reason": "It follows up on a booking the lead made.",
        "header": "Thanks for coming",
        "body": "Hi {{1}}, thank you for joining us at {{2}}. We hope to see you again soon!",
        "footer": "EventCo",
        "buttons": [
            {"type": "quick_reply", "text": "Next event?", "url": None, "phone_number": None}
        ],
        "variables": [
            {"part": "body", "key": "1", "example": "Asha", "source": "lead.name"},
            {"part": "body", "key": "2", "example": "Saturday Mixer", "source": "offering.name"},
        ],
    }
    data.update(fields)
    return Draft.model_validate(data)


def var(part, key, example="x", source="given"):
    return {"part": part, "key": key, "example": example, "source": source}


def button(type_, text, url=None, phone=None):
    return {"type": type_, "text": text, "url": url, "phone_number": phone}


def test_a_good_draft_passes():
    assert check_draft(draft()) == []


@pytest.mark.parametrize("name", ["Booking", "booking-thanks", "booking thanks", "", "x" * 513])
def test_the_name_is_lowercase_letters_numbers_and_underscores(name):
    problems = check_draft(draft(name=name))
    assert any(p.startswith("name:") and "lowercase" in p for p in problems), problems


def test_the_name_must_be_new():
    problems = check_draft(draft(), existing=["booking_thank_you"])
    assert problems == ["name: booking_thank_you already exists in templates.yaml; choose another"]


def test_the_language_is_a_meta_language_code():
    assert any(p.startswith("language:") for p in check_draft(draft(language="English")))
    assert check_draft(draft(language="en_US")) == []


@pytest.mark.parametrize(("field", "limit"), [("header", 60), ("body", 1024), ("footer", 60)])
def test_length_limits(field, limit):
    text = "Hi {{1}}, " + "a" * limit + " ok" if field == "body" else "a" * (limit + 1)
    problems = check_draft(draft(**{field: text}))
    assert f"{field}: {len(text)} characters; Meta allows at most {limit}" in problems


def test_the_body_is_required():
    assert "body: write the message" in check_draft(draft(body="  ", variables=[]))


def test_variables_are_numbered_in_order_with_no_gaps():
    problems = check_draft(
        draft(
            body="Hi {{1}}, see you at {{3}} today.",
            variables=[var("body", "1"), var("body", "3")],
        )
    )
    assert (
        "body: number the variables {{1}}, {{2}}, ... in order with no gaps; found {{1}}, {{3}}"
        in problems
    )

    problems = check_draft(
        draft(
            body="Hi {{2}}, see you at {{1}} today.", variables=[var("body", "1"), var("body", "2")]
        )
    )
    assert any("in order" in p for p in problems)


def test_named_variables_are_not_used():
    problems = check_draft(draft(body="Hi {{name}}, thanks!", variables=[var("body", "name")]))
    assert any("in order" in p for p in problems)


@pytest.mark.parametrize("body", ["{{1}}, thanks for coming!", "Thanks for coming, {{1}}"])
def test_a_variable_is_not_at_the_very_start_or_end_of_the_body(body):
    problems = check_draft(draft(body=body, variables=[var("body", "1")]))
    assert any("start or end" in p for p in problems), problems


def test_every_variable_has_an_example_and_a_source():
    problems = check_draft(
        draft(
            variables=[
                var("body", "1", example=""),
            ]
        )
    )
    assert "body {{1}}: give an example value" in problems
    assert "body {{2}}: say where its value comes from and give an example" in problems


def test_a_variable_with_no_placeholder_is_reported():
    problems = check_draft(draft(variables=[*draft().model_dump()["variables"], var("body", "3")]))
    assert "body {{3}}: there is no {{3}} in the body" in problems


def test_footer_has_no_variables_and_header_at_most_one():
    problems = check_draft(draft(footer="Ref {{1}}"))
    assert "footer: a footer can't have variables" in problems
    problems = check_draft(
        draft(
            header="{{1}} at {{2}}",
            variables=[*draft().model_dump()["variables"], var("header", "1"), var("header", "2")],
        )
    )
    assert "header: a header can have at most one variable" in problems


def test_button_limits():
    too_many = [button("quick_reply", f"Option {i}") for i in range(11)]
    assert "buttons: 11 buttons; Meta allows at most 10" in check_draft(draft(buttons=too_many))

    long = [button("quick_reply", "This button text is far too long")]
    assert any(p.startswith("button 1:") and "25" in p for p in check_draft(draft(buttons=long)))

    urls = [button("url", f"Link {i}", url="https://example.com") for i in range(3)]
    assert "buttons: at most 2 website buttons" in check_draft(draft(buttons=urls))

    phones = [button("phone_number", f"Call {i}", phone="+919876543210") for i in range(2)]
    assert "buttons: at most 1 call button" in check_draft(draft(buttons=phones))

    bad_url = [button("url", "Book", url="pay.example.com")]
    assert any("https://" in p for p in check_draft(draft(buttons=bad_url)))

    bad_phone = [button("phone_number", "Call us", phone="98765")]
    assert any("international format" in p for p in check_draft(draft(buttons=bad_phone)))


def test_a_url_button_may_end_with_one_variable():
    ok = draft(
        buttons=[button("url", "View ticket", url="https://tickets.example.com/{{1}}")],
        variables=[*draft().model_dump()["variables"], var("button 1", "1", "AB12", "given")],
    )
    assert check_draft(ok) == []
    middle = draft(
        buttons=[button("url", "View ticket", url="https://example.com/{{1}}/view")],
        variables=[*draft().model_dump()["variables"], var("button 1", "1", "AB12", "given")],
    )
    assert any("end of the link" in p for p in check_draft(middle))


def test_meta_payload_has_each_component_with_examples():
    payload = meta_payload(
        draft(
            buttons=[button("url", "View ticket", url="https://tickets.example.com/{{1}}")],
            variables=[*draft().model_dump()["variables"], var("button 1", "1", "AB12", "given")],
        )
    )

    assert payload["name"] == "booking_thank_you"
    assert payload["category"] == "UTILITY"
    kinds = [c["type"] for c in payload["components"]]
    assert kinds == ["HEADER", "BODY", "FOOTER", "BUTTONS"]
    body = payload["components"][1]
    assert body["example"] == {"body_text": [["Asha", "Saturday Mixer"]]}
    url = payload["components"][3]["buttons"][0]
    assert url == {
        "type": "URL",
        "text": "View ticket",
        "url": "https://tickets.example.com/{{1}}",
        "example": ["https://tickets.example.com/AB12"],
    }


def test_a_url_with_the_same_variable_twice_is_refused():
    twice = draft(
        buttons=[button("url", "View ticket", url="https://t.example.com/{{1}}/view/{{1}}")],
        variables=[*draft().model_dump()["variables"], var("button 1", "1", "AB12", "given")],
    )
    assert any("end of the link" in p for p in check_draft(twice))
