"""Read the prices, dates, times, links and phone numbers a reply states.

Plain regular expressions, no AI: the same text always gives the same facts. Each function
returns facts in the order they appear in the text. The `find_*` functions also say where each
fact sits (`Found.start` to `Found.end`), so the Desk can mark it in the draft (BW-51); the
`extract_*` functions return the values alone. Links are removed before looking for
the other facts, so digits inside a URL are never read as a price, date or phone number.

When unsure, these functions lean towards reading a fact: a fact that wrongly fails a check
only sends a draft to the owner, while a missed fact could let a wrong reply through.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Found[T]:
    """One fact and where it sits in the text: `text[start:end]` is how the reply wrote it."""

    start: int
    end: int
    value: T


# ---------------------------------------------------------------- links

_URL = re.compile(r"(?:https?://|(?<![a-z0-9.])www\.)[^\s<>\"']+", re.IGNORECASE)
_URL_TRAILING = ".,;:!?'\""
_URL_BRACKETS = {")": "(", "]": "[", "}": "{"}
# WhatsApp and Markdown emphasis: *bold*, _italic_, ~strike~.
_EMPHASIS = re.compile(r"[*_~]+$")


def _strip_trailing(url: str) -> str:
    """Drop trailing punctuation, and closing brackets only when the link has no matching
    opening one: "(see https://x)" loses its ")", ".../A_(b)" keeps it."""
    while url:
        last = url[-1]
        if last in _URL_TRAILING:
            url = url[:-1]
        elif last in _URL_BRACKETS and url.count(_URL_BRACKETS[last]) < url.count(last):
            url = url[:-1]
        else:
            return url
    return url


def _clean_url(text: str, m: re.Match[str]) -> str:
    url = _strip_trailing(m.group())
    # Drop closing emphasis only when the same markers open right before the link, so
    # "*https://x*" loses its stars but "https://x/a*" or "https://x/my_page_" keep theirs.
    opening = _EMPHASIS.search(text[: m.start()])
    if opening:
        closing = re.escape(opening.group())
        url = _strip_trailing(re.sub(rf"{closing}$", "", url))
    return url


def find_urls(text: str) -> list[Found[str]]:
    """Links starting with http://, https:// or www., without trailing punctuation or the
    emphasis markers wrapped around them."""
    found = []
    for m in _URL.finditer(text):
        url = _clean_url(text, m)
        found.append(Found(m.start(), m.start() + len(url), url))
    return found


def extract_urls(text: str) -> list[str]:
    return [f.value for f in find_urls(text)]


def _without_urls(text: str) -> str:
    """Blank out links, keeping every other character at the same position."""
    return _URL.sub(lambda m: " " * len(m.group()), text)


# ---------------------------------------------------------------- prices

# 1,500 / 1,50,000 (Indian grouping) / 1500 / 499.50, then an optional k for thousands.
_NUMBER = r"(?P<num>\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?P<k>k(?![a-z]))?"


def _amount_patterns(symbols: list[str]) -> tuple[re.Pattern[str], re.Pattern[str]]:
    def one(sym: str) -> str:
        pattern = re.escape(sym)
        # A word-like symbol (Rs) must not be the end of a longer word (Mrs) or start one
        # (Rsvp). A sign like ₹ may touch letters: "Pay₹1500", "500₹only".
        if sym[0].isalpha():
            pattern = rf"(?<![a-z]){pattern}"
        if sym[-1].isalpha():
            pattern = rf"{pattern}(?![a-z])"
        return pattern

    # Longest first, so "INR" wins over a shorter symbol it might contain.
    names = sorted({s.rstrip(".") for s in symbols if s.rstrip(".")}, key=len, reverse=True)
    symbol = rf"(?:{'|'.join(one(s) for s in names)})\.?"
    before = re.compile(rf"{symbol}\s*{_NUMBER}", re.IGNORECASE)
    # Not the tail of a bigger number ("1,500", "2.5k"), but a comma between two prices is fine.
    after = re.compile(rf"(?<!\d)(?<!\d[.,]){_NUMBER}\s*{symbol}", re.IGNORECASE)
    return before, after


def _to_decimal(num: str, thousands: bool) -> Decimal:
    value = Decimal(num.replace(",", ""))
    if thousands:
        value *= 1000
        if value == value.to_integral_value():
            value = value.to_integral_value()
    return value


def extract_amounts(text: str, symbols: list[str]) -> list[Decimal]:
    return [f.value for f in find_amounts(text, symbols)]


def find_amounts(text: str, symbols: list[str]) -> list[Found[Decimal]]:
    """Amounts written next to a currency symbol, before it (₹1500) or after it (1500 rs).

    Matching ignores case, and a dot after the symbol is allowed (Rs. 1500). A number with
    no symbol next to it is never an amount.
    """
    if not symbols:
        return []
    clean = _without_urls(text)
    before, after = _amount_patterns(symbols)
    found: list[tuple[int, Found[Decimal]]] = []
    taken: list[tuple[int, int]] = []
    for pattern in (before, after):
        for m in pattern.finditer(clean):
            span = m.span("num")
            if any(start < span[1] and span[0] < end for start, end in taken):
                continue  # "₹500 Rs 600": 500 already belongs to ₹
            taken.append(span)
            value = _to_decimal(m.group("num"), bool(m.group("k")))
            # The mark covers the symbol too ("₹1200", "1500 rs"); order follows the number.
            found.append((span[0], Found(m.start(), m.end(), value)))
    return [f for _, f in sorted(found, key=lambda item: item[0])]


# ---------------------------------------------------------------- dates

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}  # fmt: skip
_MONTH = (
    r"(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?"
)
_DAY = r"(?P<day>\d{1,2})(?!\d)(?:st|nd|rd|th)?"
# ", 2026", ",2026" or " 2026"; only 19xx/20xx, so "21 Dec 1500 guests" has no year.
_YEAR = r"(?:(?:,\s*|\s+)(?P<year>(?:19|20)\d{2})(?!\d))?"

_DAY_MONTH = re.compile(rf"\b{_DAY}\s+(?:of\s+)?{_MONTH}{_YEAR}", re.IGNORECASE)
# "21 Dec 7 pm": the 7 is a time, not "Dec 7".
_NOT_A_TIME = r"(?!\s*(?:[:.]\d|[ap]\.?m\b))"
_MONTH_DAY = re.compile(rf"\b{_MONTH}\s*{_DAY}\b{_NOT_A_TIME}{_YEAR}", re.IGNORECASE)
_NUMERIC = re.compile(
    r"(?<![\d/])(?P<day>\d{1,2})/(?P<month>\d{1,2})(?:/(?P<year>\d{4}|\d{2}))?(?![\d/])"
)

_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_WEEKDAY_NAME = r"mon|tue(?:s)?|wed(?:nes)?|thu(?:r(?:s)?)?|fri|sat(?:ur)?|sun"
# "this"/"next"/"on" and the full name (Saturday) ignore case. A bare short name must be
# capitalised (Sat, Sun), so "we sat down" and "the sun" are not dates.
_WEEKDAY = re.compile(
    rf"\b(?:(?P<prefix>(?i:this|next|on))\s+(?P<pname>(?i:(?:{_WEEKDAY_NAME})(?:day)?))"
    rf"|(?P<full>(?i:(?:{_WEEKDAY_NAME})day))"
    rf"|(?P<short>(?:Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)))\b\.?"
)
_RELATIVE = re.compile(r"\b(?P<word>today|tomorrow)\b", re.IGNORECASE)

# What may sit between a weekday and the date it names: "Sat 19 Dec", "19 Dec (Sat)".
_GLUE = re.compile(r"[\s,()\-]*")


def _local_today(now: datetime, tz: str) -> date:
    zone = ZoneInfo(tz)
    if now.tzinfo is None:
        return now.replace(tzinfo=zone).date()
    return now.astimezone(zone).date()


class NoYear(date):
    """A date written without a year ("19 Dec"). Its year is a guess: the next one on or
    after today. The checks compare it by day and month only, so a reply about an event that
    has already happened ("our last mixer was on 19 Dec") is not read as next year's date.
    See `same_date`."""


def same_date(stated: date, known: date) -> bool:
    """Whether a date a reply states agrees with one the knowledge gives. A reply date written
    without a year agrees on day and month alone; one written with a year must be exact, even
    against knowledge text that leaves the year out ("Mixer on 19 Dec" in an offering's
    details), so restating a date can't let a wrong year through."""
    if isinstance(stated, NoYear):
        return (stated.month, stated.day) == (known.month, known.day)
    return stated == known


def _next_on_or_after(today: date, month: int, day: int) -> date | None:
    """The first month/day on or after today (looking far enough ahead for 29 Feb)."""
    for year in range(today.year, today.year + 9):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate >= today:
            return candidate
    return None


def _make_date(today: date, day: int, month: int, year: int | None) -> date | None:
    if year is None:
        guess = _next_on_or_after(today, month, day)
        return None if guess is None else NoYear(guess.year, guess.month, guess.day)
    if year < 100:
        year += 2000
    try:
        return date(year, month, day)
    except ValueError:
        return None


def extract_dates(text: str, now: datetime, tz: str, relative: bool = True) -> list[date]:
    return [f.value for f in find_dates(text, now, tz, relative)]


def find_dates(text: str, now: datetime, tz: str, relative: bool = True) -> list[Found[date]]:
    """Dates a reply names, resolved in the business's timezone `tz`.

    `21 Dec`, `21st December`, `Dec 21`, `December 21, 2026`, `21/12` and `21/12/2026` (day
    first), weekdays with an optional `this`/`next`/`on`, `today` and `tomorrow`. A date
    without a year is a `NoYear`, dated the next one on or after today. `this Sat` (or just
    `Sat`) is the next Saturday on or after today; `next Sat` is the one a week after that.
    A weekday written next to a full date (`Sat 19 Dec`) is part of that date, not a second
    one. A naive `now` is taken to be in `tz` already. With ``relative=False`` only dates
    written out in full count: weekdays, `today` and `tomorrow` are skipped.
    """
    clean = _without_urls(text)
    today = _local_today(now, tz)
    found: list[tuple[int, int, date]] = []

    for pattern in (_DAY_MONTH, _MONTH_DAY):
        for m in pattern.finditer(clean):
            month = _MONTHS[m.group("month")[:3].lower()]
            year = int(m.group("year")) if m.group("year") else None
            if any(start < m.end() and m.start() < end for start, end, _ in found):
                continue  # "21 Dec 2026" already read; don't read "Dec 2..." again
            if (d := _make_date(today, int(m.group("day")), month, year)) is not None:
                found.append((m.start(), m.end(), d))
    for m in _NUMERIC.finditer(clean):
        if m.group() == "24/7":
            continue  # "open 24/7"
        year = int(m.group("year")) if m.group("year") else None
        month = int(m.group("month"))
        if 1 <= month <= 12:
            if (d := _make_date(today, int(m.group("day")), month, year)) is not None:
                found.append((m.start(), m.end(), d))

    explicit = [(start, end) for start, end, _ in found]

    def next_to_explicit(start: int, end: int) -> bool:
        # Only the text between the weekday and the date, whichever comes first.
        return any(
            _GLUE.fullmatch(clean[end:e_start] if e_start >= end else clean[e_end:start])
            for e_start, e_end in explicit
            if e_start >= end or e_end <= start
        )

    for m in _WEEKDAY.finditer(clean) if relative else ():
        name = (m.group("pname") or m.group("full") or m.group("short")).lower()
        if name[:3] not in _WEEKDAYS:
            continue
        if next_to_explicit(m.start(), m.end()):
            continue
        ahead = (_WEEKDAYS[name[:3]] - today.weekday()) % 7
        if (m.group("prefix") or "").lower() == "next":
            ahead += 7
        found.append((m.start(), m.end(), today + timedelta(days=ahead)))

    for m in _RELATIVE.finditer(clean) if relative else ():
        offset = 1 if m.group("word").lower() == "tomorrow" else 0
        found.append((m.start(), m.end(), today + timedelta(days=offset)))

    return [Found(start, end, d) for start, end, d in sorted(found, key=lambda item: item[0])]


# ---------------------------------------------------------------- times

_TWELVE_HOUR = re.compile(
    r"(?<![\d.:])(?P<hour>\d{1,2})(?:[:.](?P<minute>[0-5]\d))?\s*(?P<half>[ap])\.?m\b\.?",
    re.IGNORECASE,
)
_TWENTY_FOUR_HOUR = re.compile(r"(?<![\d.:])(?P<hour>[01]?\d|2[0-3]):(?P<minute>[0-5]\d)(?![\d:])")


def extract_times(text: str) -> list[time]:
    return [f.value for f in find_times(text)]


def find_times(text: str) -> list[Found[time]]:
    """Times of day: `7 pm`, `7pm`, `7:30 PM`, `7.30 pm`, `10 a.m.` and 24-hour `19:00`."""
    clean = _without_urls(text)
    found: list[Found[time]] = []
    taken: list[tuple[int, int]] = []
    for m in _TWELVE_HOUR.finditer(clean):
        hour = int(m.group("hour"))
        if not 1 <= hour <= 12:
            continue
        hour = hour % 12 + (12 if m.group("half").lower() == "p" else 0)
        # "7:30 PM." ends a sentence; only "p.m." keeps its last dot.
        written = m.group().lower()
        end = m.end() - (written.endswith(".") and not written.endswith(".m."))
        found.append(Found(m.start(), end, time(hour, int(m.group("minute") or 0))))
        taken.append(m.span())
    for m in _TWENTY_FOUR_HOUR.finditer(clean):
        if any(start < m.end() and m.start() < end for start, end in taken):
            continue  # already read as 7:30 PM
        found.append(Found(m.start(), m.end(), time(int(m.group("hour")), int(m.group("minute")))))
    return sorted(found, key=lambda f: f.start)


# ---------------------------------------------------------------- phone numbers

# Digits with single spaces or hyphens between them, optionally after a +. Commas, dots and
# slashes end a run, so "9876543210,9876543211" is two numbers; pieces of amounts and dates
# ("1,50,00,000", "21/12/2026") are each far shorter than a phone number.
_PHONE = re.compile(r"(?<![\w+])\+?\d(?:[ \-]?\d)+(?!\d)")
_MIN_PHONE_DIGITS = 10


def extract_phones(text: str) -> list[str]:
    return [f.value for f in find_phones(text)]


def find_phones(text: str) -> list[Found[str]]:
    """Phone numbers as bare digit strings (`+91 98765 43210` -> `919876543210`).

    A run of digits, single spaces and hyphens counts when it has at least 10 digits.
    """
    phones = []
    for m in _PHONE.finditer(_without_urls(text)):
        digits = re.sub(r"\D", "", m.group())
        if len(digits) >= _MIN_PHONE_DIGITS:
            phones.append(Found(m.start(), m.end(), digits))
    return phones
