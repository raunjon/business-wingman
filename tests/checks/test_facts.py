from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from wingman_leads.checks.facts import (
    extract_amounts,
    extract_dates,
    extract_phones,
    extract_times,
    extract_urls,
    find_amounts,
    find_dates,
    find_phones,
    find_times,
    find_urls,
)

TZ = "Asia/Kolkata"
# A Wednesday morning in the business's timezone.
NOW = datetime(2026, 12, 16, 10, 0, tzinfo=ZoneInfo(TZ))
SYMBOLS = ["₹", "Rs", "INR"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("It's ₹1500", [1500]),
        ("₹1,500 per person", [1500]),
        ("Rs 1500", [1500]),
        ("Rs. 1,500/-", [1500]),
        ("rs.1500", [1500]),
        ("INR 1500", [1500]),
        ("1500 rs", [1500]),
        ("1500 INR only", [1500]),
        ("₹1.5k", [1500]),
        ("Rs 1.5K", [1500]),
        ("1.5k rs", [1500]),
        ("₹ 1,50,000", [150000]),
        ("₹499.50", [Decimal("499.50")]),
        ("₹1500 or ₹1,200 for members", [1500, 1200]),
        ("₹500 Rs 600", [500, 600]),
        ("Pay₹1500 today", [1500]),
        ("500₹only", [500]),
        ("500 Rs,600 Rs", [500, 600]),
        ("1,500 rs", [1500]),
        ("2.5k rs", [2500]),
        # Not prices: no currency symbol next to the number.
        ("we had 1500 guests", []),
        ("call 9876543210", []),
        ("1.5k people came", []),
        ("Mrs 500 called", []),
        ("15 hrs of music", []),
        ("Table 12 at 7 pm on 21 Dec", []),
        ("no numbers at all", []),
    ],
)
def test_extract_amounts(text, expected):
    assert extract_amounts(text, SYMBOLS) == [Decimal(n) for n in expected]


def test_extract_amounts_ignores_numbers_inside_links():
    assert extract_amounts("see https://example.com/rs/1500", SYMBOLS) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("21 Dec", [date(2026, 12, 21)]),
        ("21st December", [date(2026, 12, 21)]),
        ("on the 2nd of Jan", [date(2027, 1, 2)]),
        ("Dec 21", [date(2026, 12, 21)]),
        ("Dec. 21st", [date(2026, 12, 21)]),
        ("December 19, 2026", [date(2026, 12, 19)]),
        ("19 December 2027", [date(2027, 12, 19)]),
        ("Dec 21,2027", [date(2027, 12, 21)]),
        ("21 Dec,2027", [date(2027, 12, 21)]),
        ("21 Dec 1500 guests", [date(2026, 12, 21)]),
        ("Sat 19 Dec", [date(2026, 12, 19)]),
        ("Saturday, 19 December", [date(2026, 12, 19)]),
        ("19 Dec (Sat)", [date(2026, 12, 19)]),
        ("21/12", [date(2026, 12, 21)]),
        ("21/12/2026", [date(2026, 12, 21)]),
        ("5/1/27", [date(2027, 1, 5)]),
        ("this Sat", [date(2026, 12, 19)]),
        ("next Sat", [date(2026, 12, 26)]),
        ("on Saturday", [date(2026, 12, 19)]),
        ("Sat", [date(2026, 12, 19)]),
        ("this Wednesday", [date(2026, 12, 16)]),
        ("next wed", [date(2026, 12, 23)]),
        ("today", [date(2026, 12, 16)]),
        ("Tomorrow", [date(2026, 12, 17)]),
        ("5 Jan", [date(2027, 1, 5)]),
        ("16 Dec", [date(2026, 12, 16)]),
        ("15 Dec", [date(2027, 12, 15)]),
        ("21 Dec or 28 Dec", [date(2026, 12, 21), date(2026, 12, 28)]),
        ("Sat 21 Dec 7 pm", [date(2026, 12, 21)]),
        ("Saturday or 21 Dec", [date(2026, 12, 19), date(2026, 12, 21)]),
        ("21 Dec or Saturday", [date(2026, 12, 21), date(2026, 12, 19)]),
        ("21 Dec 7:30 pm", [date(2026, 12, 21)]),
        ("21 Dec 5 Jan", [date(2026, 12, 21), date(2027, 1, 5)]),
        # Not dates.
        ("no dates here", []),
        ("we sat down", []),
        ("under the sun", []),
        ("December 2026", []),
        ("31/02", []),
        ("open 24/7", []),
        ("SMS us", []),
        ("13/13", []),
        ("₹1,500 at 7 pm", []),
        ("https://example.com/21/12", []),
    ],
)
def test_extract_dates(text, expected):
    assert extract_dates(text, NOW, TZ) == expected


@pytest.mark.parametrize("text", ["this Sat", "Saturday", "on Sat", "today", "tomorrow"])
def test_extract_dates_can_skip_relative_dates(text):
    assert extract_dates(text, NOW, TZ, relative=False) == []


def test_extract_dates_keeps_full_dates_when_skipping_relative_ones():
    assert extract_dates("Sat 19 Dec, then tomorrow", NOW, TZ, relative=False) == [
        date(2026, 12, 19)
    ]


def test_extract_dates_resolves_in_business_timezone():
    # 20:00 UTC on the 16th is already the 17th in India.
    late_utc = datetime(2026, 12, 16, 20, 0, tzinfo=ZoneInfo("UTC"))

    assert extract_dates("today", late_utc, TZ) == [date(2026, 12, 17)]


def test_extract_dates_treats_naive_now_as_business_time():
    assert extract_dates("tomorrow", datetime(2026, 12, 16, 23, 30), TZ) == [date(2026, 12, 17)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("at 7 pm", [time(19, 0)]),
        ("at 7pm", [time(19, 0)]),
        ("7:30 PM", [time(19, 30)]),
        ("7.30 pm", [time(19, 30)]),
        ("10 a.m.", [time(10, 0)]),
        ("12 pm", [time(12, 0)]),
        ("12 am", [time(0, 0)]),
        ("19:00", [time(19, 0)]),
        ("doors 18:30, show 19:00", [time(18, 30), time(19, 0)]),
        # Not times.
        ("Rs 1,500", []),
        ("13 pm", []),
        ("25:00", []),
        ("7 pmt", []),
        ("21 Dec", []),
    ],
)
def test_extract_times(text, expected):
    assert extract_times(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("pay at https://pay.example.com/x", ["https://pay.example.com/x"]),
        ("details: http://example.com/a?b=1.", ["http://example.com/a?b=1"]),
        ("(see https://example.com/page)", ["https://example.com/page"]),
        ("visit www.example.com, thanks", ["www.example.com"]),
        ("Pay at *https://pay.example.com/x*", ["https://pay.example.com/x"]),
        ("**https://pay.example.com/x**.", ["https://pay.example.com/x"]),
        ("_www.example.com/a_", ["www.example.com/a"]),
        ("(~https://example.com/old~)", ["https://example.com/old"]),
        ("https://example.com/search?q=a*", ["https://example.com/search?q=a*"]),
        ("https://example.com/my_page_", ["https://example.com/my_page_"]),
        (
            "[Pay](https://pay.example.com/pay_(deposit))",
            ["https://pay.example.com/pay_(deposit)"],
        ),
        ("(see https://en.example.org/wiki/A_(b))", ["https://en.example.org/wiki/A_(b)"]),
        ("https://example.com/x).", ["https://example.com/x"]),
        ("no link here", []),
    ],
)
def test_extract_urls(text, expected):
    assert extract_urls(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("+91 98765 43210", ["919876543210"]),
        ("call 9876543210", ["9876543210"]),
        ("+91-98765-43210", ["919876543210"]),
        ("Call 9876543210,9876543211", ["9876543210", "9876543211"]),
        ("9876543210, 9876543211.", ["9876543210", "9876543211"]),
        ("call 9876543210/9876543211", ["9876543210", "9876543211"]),
        ("WhatsApp 98765 43210 or 022 2345 6789", ["9876543210", "02223456789"]),
        # Not phones.
        ("₹1,500 for 2", []),
        ("21/12/2026", []),
        ("₹1,50,00,000", []),
        ("call 12345", []),
        ("https://example.com/9876543210", []),
    ],
)
def test_extract_phones(text, expected):
    assert extract_phones(text) == expected


# ---------------------------------------------------------------- where each fact sits (BW-51)


def _spans(found, text):
    return [text[f.start : f.end] for f in found]


def test_find_gives_where_each_fact_is_written():
    text = (
        "Hi Rohan! Tickets are ₹1200 per person, 2400 rs for two. Sat 19 Dec at 7:30 PM. "
        "Pay at *https://pay.example.com/ev1*. Call +91 98765 43210."
    )

    assert _spans(find_amounts(text, SYMBOLS), text) == ["₹1200", "2400 rs"]
    assert _spans(find_dates(text, NOW, TZ), text) == ["19 Dec"]
    assert _spans(find_times(text), text) == ["7:30 PM"]
    assert _spans(find_urls(text), text) == ["https://pay.example.com/ev1"]
    assert _spans(find_phones(text), text) == ["+91 98765 43210"]


def test_find_keeps_the_values_extract_gives():
    text = "₹1,500 on 21/12, then Dec 22 at 19:00; www.example.com/a."

    assert [f.value for f in find_amounts(text, SYMBOLS)] == extract_amounts(text, SYMBOLS)
    assert [f.value for f in find_dates(text, NOW, TZ)] == extract_dates(text, NOW, TZ)
    assert [f.value for f in find_times(text)] == extract_times(text)
    assert [f.value for f in find_urls(text)] == extract_urls(text)
