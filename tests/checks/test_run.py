from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from wingman_leads.assistant.schema import DraftResult
from wingman_leads.checks.run import CheckFailure, mark_facts, run_checks
from wingman_leads.db.models import Draft, Lead
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import Faq, Knowledge

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
# Wednesday 16 Dec 2026, 10 AM in Mumbai; EventCo's current event (ev1) is Sat 19 Dec, 7 PM.
NOW = datetime(2026, 12, 16, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
EV1 = "Saturday Mixer, Bandra"


@pytest.fixture(scope="module")
def k() -> Knowledge:
    return load_knowledge(EXAMPLES / "eventco")


@pytest.fixture
def k_with_phone(k: Knowledge) -> Knowledge:
    call_us = Faq(id="call-us", question="Can I call you?", answer="Yes, on 98765 43210.")
    return k.model_copy(update={"faqs": [*k.faqs, call_us]})


def draft(
    reply: str,
    citations: list[str] | None = None,
    categories: list[str] | None = None,
) -> DraftResult:
    return DraftResult(
        categories=categories if categories is not None else ["date_venue", "price"],
        reply=reply,
        citations=citations if citations is not None else ["offering:ev1"],
        confidence="high",
        needs_human=False,
        needs_human_reason="",
        language="en",
    )


def test_clean_draft_passes(k):
    assert run_checks(draft("It's on Sat 19 Dec at 7 pm, ₹1500."), k, NOW) == []


def test_this_sat_for_the_19_dec_event_passes_on_16_dec(k):
    assert run_checks(draft("See you this Sat at 7 pm!"), k, NOW) == []


@pytest.mark.parametrize("price", ["₹1,500", "Rs 1.5k", "Rs. 1,500/-", "1500 INR"])
def test_formatted_price_passes(k, price):
    assert run_checks(draft(f"Tickets are {price}."), k, NOW) == []


def test_time_in_cited_details_passes(k):
    # ev1's details say "Ends around 10 PM".
    assert run_checks(draft("It runs from 7 pm and ends around 10 pm."), k, NOW) == []


def test_past_offering_facts_pass_when_it_is_cited(k):
    reply = "Our November evening was ₹1200 at 7:30 pm."
    assert run_checks(draft(reply, citations=["offering:ev0"]), k, NOW) == []


def test_wrong_price(k):
    assert run_checks(draft("It's ₹1200."), k, NOW) == [
        CheckFailure("price_mismatch", f"₹1200 doesn't match the ₹1500 in {EV1}")
    ]


def test_price_without_offering_citation(k):
    reply = draft("Entry is ₹1500 with a drink.", citations=["faq:whats-included"])

    assert run_checks(reply, k, NOW) == [
        CheckFailure("price_mismatch", "₹1500 isn't in any cited entry")
    ]


def test_wrong_date(k):
    assert run_checks(draft("See you on 20 Dec."), k, NOW) == [
        CheckFailure("date_mismatch", f"20 Dec doesn't match the Sat 19 Dec 2026 in {EV1}")
    ]


# After an event, a reply naming its date without a year ("Sat 19 Dec") is about that event,
# not the same day next year.
AFTER_EV1 = datetime(2026, 12, 21, 20, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


def test_date_of_an_event_that_has_passed_passes(k):
    reply = draft("Our last mixer was on Sat 19 Dec.")

    assert run_checks(reply, k, AFTER_EV1) == []
    assert [m.ok for m in mark_facts(reply.reply, ["offering:ev1"], k, AFTER_EV1)] == [True]


def test_date_months_back_passes(k):
    # ev0 was Fri 20 Nov 2026; from 21 Dec, "20 Nov" is a month back, not eleven ahead.
    reply = draft("That one was on 20 Nov at 7:30 pm.", citations=["offering:ev0"])

    assert run_checks(reply, k, AFTER_EV1) == []


def test_wrong_date_without_a_year_still_fails_after_the_event(k):
    assert run_checks(draft("Our last mixer was on 18 Dec."), k, AFTER_EV1) == [
        CheckFailure("date_mismatch", f"18 Dec doesn't match the Sat 19 Dec 2026 in {EV1}")
    ]


def test_date_with_the_wrong_year_fails(k):
    assert run_checks(draft("See you on 19 Dec 2027."), k, NOW) == [
        CheckFailure("date_mismatch", f"Sun 19 Dec 2027 doesn't match the Sat 19 Dec 2026 in {EV1}")
    ]


def test_yearless_date_in_cited_text_does_not_allow_a_wrong_year(k):
    # ev1's details repeat its date without a year; that must not vouch for 2027.
    ev1 = next(o for o in k.offerings if o.id == "ev1")
    restated = ev1.model_copy(update={"details": f"{ev1.details} Mixer on 19 Dec."})
    offerings = [restated if o.id == "ev1" else o for o in k.offerings]
    k_restated = k.model_copy(update={"offerings": offerings})
    reply = draft("See you on 19 Dec 2027.")

    assert [f.code for f in run_checks(reply, k_restated, NOW)] == ["date_mismatch"]
    assert [m.ok for m in mark_facts(reply.reply, ["offering:ev1"], k_restated, NOW)] == [False]


def test_weekday_in_an_offering_name_does_not_allow_a_date(k):
    # ev0 is "Friday Mixer, Lower Parel" on Fri 20 Nov; "Friday" must not allow Fri 18 Dec.
    failures = run_checks(
        draft("That event is on 18 Dec 2026.", citations=["offering:ev0"]), k, NOW
    )

    assert failures == [
        CheckFailure(
            "date_mismatch",
            "Fri 18 Dec 2026 doesn't match the Fri 20 Nov 2026 in Friday Mixer, Lower Parel",
        )
    ]


def test_relative_words_in_cited_text_do_not_allow_dates(k):
    weekly = Faq(id="weekly", question="When do you meet?", answer="Every Saturday, from tomorrow.")
    k_weekly = k.model_copy(update={"faqs": [*k.faqs, weekly]})
    reply = draft(
        "Join us this Sat or tomorrow.", citations=["faq:weekly"], categories=["date_venue"]
    )

    assert [f.detail for f in run_checks(reply, k_weekly, NOW)] == [
        "Sat 19 Dec 2026 isn't in any cited entry",
        "Thu 17 Dec 2026 isn't in any cited entry",
    ]


def test_full_date_in_cited_text_passes(k):
    special = Faq(id="nye", question="New Year's?", answer="Our New Year mixer is on 31 Dec.")
    k_nye = k.model_copy(update={"faqs": [*k.faqs, special]})
    reply = draft("See you on 31 Dec!", citations=["faq:nye"], categories=["date_venue"])

    assert run_checks(reply, k_nye, NOW) == []


def test_wrong_time(k):
    assert run_checks(draft("Doors open at 8 pm."), k, NOW) == [
        CheckFailure("time_mismatch", f"8 PM doesn't match the 7 PM or 10 PM in {EV1}")
    ]


def test_unknown_citation(k):
    failures = run_checks(draft("Yes, there's wifi.", citations=["faq:wifi"]), k, NOW)

    assert failures == [
        CheckFailure("unknown_citation", "Cites faq:wifi, which isn't in the knowledge files")
    ]


@pytest.mark.parametrize("category", ["other", "weather"])
def test_unknown_category(k, category):
    failures = run_checks(draft("Hello!", citations=[], categories=[category]), k, NOW)

    assert failures == [
        CheckFailure("unknown_category", f"'{category}' isn't one of the business's categories")
    ]


def test_sensitive_category(k):
    failures = run_checks(draft("You'll be safe.", citations=[], categories=["safety"]), k, NOW)

    assert failures == [
        CheckFailure("sensitive_category", "'safety' is sensitive, so a person should answer")
    ]


@pytest.mark.parametrize(
    "link",
    [
        "https://pay.example.com/ev1",
        "*https://pay.example.com/ev1*",
        "https://pay.example.com/ev1/",
        "HTTPS://Pay.Example.com/ev1",
    ],
)
def test_known_url_passes(k, link):
    assert run_checks(draft(f"Book here: {link}"), k, NOW) == []


@pytest.mark.parametrize(
    ("known", "stated", "passes"),
    [
        ("https://pay.example.com?token=AbC", "https://PAY.example.com?token=AbC", True),
        ("https://pay.example.com?token=AbC", "https://pay.example.com?token=abc", False),
        ("https://pay.example.com#AbC", "https://pay.example.com#abc", False),
        ("https://pay.example.com/a?t=X", "https://pay.example.com/a?t=x", False),
        ("https://pay.example.com?token=AbC/", "https://pay.example.com?token=AbC", False),
        ("https://pay.example.com#AbC/", "https://pay.example.com#AbC", False),
        ("https://pay.example.com/a/?t=X", "https://pay.example.com/a?t=X", True),
        ("https://pay.example.com/a/", "https://pay.example.com/a", True),
    ],
)
def test_query_and_fragment_keep_their_case(k, known, stated, passes):
    pay = Faq(id="pay", question="How do I pay?", answer=f"Pay at {known}")
    k_pay = k.model_copy(update={"faqs": [*k.faqs, pay]})
    reply = draft(f"Pay at {stated}", citations=["faq:pay"], categories=["booking"])

    codes = [f.code for f in run_checks(reply, k_pay, NOW)]
    assert codes == ([] if passes else ["unknown_url"])


def test_emphasised_link_in_knowledge_matches_a_plain_link(k):
    pay = Faq(id="pay", question="How do I pay?", answer="Pay at *https://pay.example.com/ev9*.")
    k_pay = k.model_copy(update={"faqs": [*k.faqs, pay]})
    reply = draft(
        "Pay at https://pay.example.com/ev9", citations=["faq:pay"], categories=["booking"]
    )

    assert run_checks(reply, k_pay, NOW) == []


@pytest.mark.parametrize(
    ("known", "stated", "passes"),
    [
        ("*https://pay.example.com/ev9*", "https://pay.example.com/ev9*", False),
        ("https://pay.example.com/c?items[]=AbC", "https://pay.example.com/c?items", False),
        ("https://pay.example.com/c?items[]=AbC", "https://pay.example.com/c?items[]=AbC", True),
        ("[map](https://example.com/a_(b))", "https://example.com/a_(b)", True),
    ],
)
def test_known_links_are_read_like_reply_links(k, known, stated, passes):
    pay = Faq(id="pay", question="How do I pay?", answer=f"Pay at {known}")
    k_pay = k.model_copy(update={"faqs": [*k.faqs, pay]})
    reply = draft(f"Pay at {stated} now", citations=["faq:pay"], categories=["booking"])

    codes = [f.code for f in run_checks(reply, k_pay, NOW)]
    assert codes == ([] if passes else ["unknown_url"])


def test_unknown_url(k):
    failures = run_checks(draft("Pay at https://pay.example.com/ev2"), k, NOW)

    assert failures == [
        CheckFailure("unknown_url", "https://pay.example.com/ev2 isn't in the knowledge files")
    ]


def test_url_with_different_path_case_fails(k):
    # Paths and tokens are case-sensitive; only the scheme and host are not.
    failures = run_checks(draft("Pay at https://pay.example.com/EV1"), k, NOW)

    assert [f.code for f in failures] == ["unknown_url"]


@pytest.mark.parametrize("phone", ["98765 43210", "+91 98765 43210", "+91-98765-43210"])
def test_known_phone_passes(k_with_phone, phone):
    reply = draft(f"Call us on {phone}.", citations=["faq:call-us"], categories=["booking"])

    assert run_checks(reply, k_with_phone, NOW) == []


@pytest.mark.parametrize(
    "link", ["www.example.com/9876543210", "https://example.com/t/98765-43210"]
)
def test_digits_inside_a_knowledge_link_are_not_a_phone(k, link):
    site = Faq(id="site", question="Website?", answer=f"See {link} for details.")
    k_site = k.model_copy(update={"faqs": [*k.faqs, site]})
    reply = draft("Call 9876543210.", citations=["faq:site"], categories=["booking"])

    assert [f.code for f in run_checks(reply, k_site, NOW)] == ["unknown_phone"]


def test_unknown_phone(k_with_phone):
    reply = draft("Call 91234 56789.", citations=["faq:call-us"], categories=["booking"])

    assert run_checks(reply, k_with_phone, NOW) == [
        CheckFailure("unknown_phone", "9123456789 isn't in the knowledge files")
    ]


def test_each_wrong_value_is_reported_once(k):
    failures = run_checks(draft("₹1200 now, ₹1200 at the door."), k, NOW)

    assert [f.code for f in failures] == ["price_mismatch"]


def test_failures_come_in_a_stable_order(k):
    reply = draft(
        "On 20 Dec at 8 pm for ₹1200, pay at https://x.example.com",
        citations=["offering:ev1", "faq:nope"],
        categories=["complaint", "weather"],
    )

    assert [f.code for f in run_checks(reply, k, NOW)] == [
        "unknown_citation",
        "unknown_category",
        "sensitive_category",
        "price_mismatch",
        "date_mismatch",
        "time_mismatch",
        "unknown_url",
    ]


def test_failures_are_stored_on_the_draft(session, k):
    failures = run_checks(draft("It's ₹1200."), k, NOW)
    lead = Lead(channel="simulator", external_id="lead-1")
    session.add(lead)
    session.flush()
    session.add(
        Draft(
            lead_id=lead.id,
            reply="It's ₹1200.",
            check_failures=[f.to_dict() for f in failures],
            model="fake",
            prompt_version="draft-v1",
            knowledge_version=k.version,
            covers_up_to_message_id=1,
        )
    )
    session.commit()
    session.expire_all()

    stored = session.scalars(select(Draft)).one()
    assert [CheckFailure(**f) for f in stored.check_failures] == failures


# ---------------------------------------------------------------- marking facts (BW-51)


def test_mark_facts_says_which_facts_match_and_where_they_came_from(k):
    reply = (
        "Hi! It's Sat 19 Dec at 7 pm, ₹1200 each. Pay at pay.example.com/ev1 or call 98765 43210."
    )

    marks = mark_facts(reply, ["offering:ev1"], k, NOW)

    assert [(reply[m.start : m.end], m.kind, m.ok) for m in marks] == [
        ("19 Dec", "date", True),
        ("7 pm", "time", True),
        ("₹1200", "price", False),
        ("98765 43210", "phone", False),
    ]
    date, _, price, phone = marks
    assert date.note == f"{EV1}: date"
    assert price.note == f"₹1200 doesn't match the ₹1500 in {EV1}"
    assert phone.note == "Not in the knowledge files"


def test_mark_facts_agrees_with_the_checks(k):
    reply = "Tickets are ₹1500 at https://pay.example.com/ev1, see you Sat 19 Dec!"

    marks = mark_facts(reply, ["offering:ev1"], k, NOW)

    assert run_checks(draft(reply), k, NOW) == []
    assert [m.ok for m in marks] == [True, True, True]
    assert marks[1].note == "In the knowledge files"


def test_mark_facts_without_a_citation_marks_every_price_unknown(k):
    [mark] = mark_facts("It's ₹1500.", [], k, NOW)

    assert not mark.ok
    assert mark.note == "₹1500 isn't in any cited entry"
