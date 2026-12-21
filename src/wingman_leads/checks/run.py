"""Check a draft against the knowledge files before it can go out on its own.

Every price, date, time, link and phone number in a reply must come from the business. A
price, date or time must appear in an entry the draft cites; a link or phone number must
appear anywhere in the knowledge files. Each failure has a stable ``code`` for routing and
stats, and a ``detail`` the owner can read.
"""

import re
from collections.abc import Callable, Hashable, Iterable
from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from decimal import Decimal

from wingman_leads.assistant.schema import DraftResult
from wingman_leads.checks.facts import (
    Found,
    NoYear,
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
    same_date,
)
from wingman_leads.knowledge.models import Entry, Faq, Knowledge, Offering

UNKNOWN_CITATION = "unknown_citation"
UNKNOWN_CATEGORY = "unknown_category"
SENSITIVE_CATEGORY = "sensitive_category"
PRICE_MISMATCH = "price_mismatch"
DATE_MISMATCH = "date_mismatch"
TIME_MISMATCH = "time_mismatch"
UNKNOWN_URL = "unknown_url"
UNKNOWN_PHONE = "unknown_phone"


@dataclass(frozen=True)
class CheckFailure:
    code: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        """The form stored in ``Draft.check_failures``."""
        return asdict(self)


def run_checks(draft: DraftResult, k: Knowledge, now: datetime) -> list[CheckFailure]:
    """Every way `draft` states something the business didn't give it; empty means clean.

    `now` resolves relative dates ("this Sat", "tomorrow") in the business's timezone.
    Failures come in a fixed order: citations, categories, then price, date, time, link
    and phone, each wrong value once.
    """
    return check_reply(draft.reply, draft.citations, draft.categories, k, now)


def check_reply(
    reply: str, citations: list[str], categories: list[str], k: Knowledge, now: datetime
) -> list[CheckFailure]:
    """`run_checks` on a draft's parts: how the reply card re-judges a stored draft against
    the knowledge as it is now, so its verdict agrees with its fact marks."""
    failures: list[CheckFailure] = []

    cited: list[Entry] = []
    for entry_id in _unique(citations):
        entry = k.entry(entry_id)
        if entry is None:
            failures.append(
                CheckFailure(
                    UNKNOWN_CITATION, f"Cites {entry_id}, which isn't in the knowledge files"
                )
            )
        else:
            cited.append(entry)

    for category_id in _unique(categories):
        category = k.category(category_id)
        if category is None:
            failures.append(
                CheckFailure(
                    UNKNOWN_CATEGORY, f"'{category_id}' isn't one of the business's categories"
                )
            )
        elif category.sensitive:
            failures.append(
                CheckFailure(
                    SENSITIVE_CATEGORY, f"'{category_id}' is sensitive, so a person should answer"
                )
            )
    # Category problems after citation problems, unknown before sensitive.
    failures.sort(
        key=lambda f: [UNKNOWN_CITATION, UNKNOWN_CATEGORY, SENSITIVE_CATEGORY].index(f.code)
    )

    tz = k.settings.timezone
    symbols = k.settings.currency_symbols
    show_price = _price_shower(k)
    prices, dates, times = _cited_values(cited, k, now)
    failures += _mismatches(
        PRICE_MISMATCH,
        extract_amounts(reply, symbols),
        prices,
        same=_same_price,
        show=show_price,
    )
    failures += _mismatches(
        DATE_MISMATCH, extract_dates(reply, now, tz), dates, same=same_date, show=_show_date
    )
    failures += _mismatches(TIME_MISMATCH, extract_times(reply), times, same=_same, show=_show_time)

    for url in _unique(extract_urls(reply), key=_url_key):
        if not _known_url(url, k):
            failures.append(CheckFailure(UNKNOWN_URL, f"{url} isn't in the knowledge files"))
    for phone in _unique(extract_phones(reply)):
        if not _known_phone(phone, k):
            failures.append(CheckFailure(UNKNOWN_PHONE, f"{phone} isn't in the knowledge files"))

    return failures


# ---------------------------------------------------------------- marking facts (BW-51)


@dataclass(frozen=True)
class FactMark:
    """One price, date, time, link or phone number in a draft, as the checks judged it.

    `reply[start:end]` is how the draft wrote it; `ok` is whether it matches the knowledge,
    and `note` says where it came from or why it doesn't match, in words the owner can read.
    """

    start: int
    end: int
    kind: str
    ok: bool
    note: str


def mark_facts(reply: str, citations: list[str], k: Knowledge, now: datetime) -> list[FactMark]:
    """Every fact `run_checks` reads out of `reply`, in the order written, each judged by the
    same rules. `now` should be when the checks ran (the draft's time), so "this Sat" means
    what it meant then. Marks never overlap: where two would, the earlier kind in
    price, date, time, link, phone order wins."""
    cited = [e for e in (k.entry(i) for i in _unique(citations)) if e is not None]
    tz = k.settings.timezone
    symbols = k.settings.currency_symbols
    show_price = _price_shower(k)
    prices, dates, times = _cited_values(cited, k, now)

    marks: list[FactMark] = []
    for kind, found, sources, same, show in (
        ("price", find_amounts(reply, symbols), prices, _same_price, show_price),
        ("date", find_dates(reply, now, tz), dates, same_date, _show_date),
        ("time", find_times(reply), times, _same, _show_time),
    ):
        for f in found:
            match = next(
                (label for label, values in sources if any(same(f.value, v) for v in values)),
                None,
            )
            if match is not None:
                marks.append(_mark(f, kind, True, f"{_strip_quotes(match)}: {kind}"))
            else:
                [failure] = _mismatches(kind, [f.value], sources, same=same, show=show)
                marks.append(_mark(f, kind, False, failure.detail))
    for f in find_urls(reply):
        ok = _known_url(f.value, k)
        marks.append(_mark(f, "link", ok, _in_files(ok)))
    for f in find_phones(reply):
        ok = _known_phone(f.value, k)
        marks.append(_mark(f, "phone", ok, _in_files(ok)))

    kept: list[FactMark] = []
    for m in marks:
        if not any(m.start < o.end and o.start < m.end for o in kept):
            kept.append(m)
    return sorted(kept, key=lambda m: m.start)


def _mark(f: Found, kind: str, ok: bool, note: str) -> FactMark:
    return FactMark(f.start, f.end, kind, ok, note)


def _in_files(ok: bool) -> str:
    return "In the knowledge files" if ok else "Not in the knowledge files"


def _strip_quotes(label: str) -> str:
    return label.strip("'")


# ---------------------------------------------------------------- what the cited entries say


def _cited_values(cited: list[Entry], k: Knowledge, now: datetime) -> tuple[list, list, list]:
    """The prices, dates and times each cited entry vouches for, as (label, values) pairs."""
    tz = k.settings.timezone
    zone = k.settings.zone
    symbols = k.settings.currency_symbols
    sources = [(_label(e), e, _texts(e)) for e in cited]

    def offering_values(read: Callable[[Offering], object]) -> list[tuple[str, list, list[str]]]:
        found = []
        for label, entry, texts in sources:
            values = []
            if isinstance(entry, Offering) and read(entry) is not None:
                values.append(read(entry))
            found.append((label, values, texts))
        return found

    prices = [
        (label, values + [a for t in texts for a in extract_amounts(t, symbols)])
        for label, values, texts in offering_values(lambda o: o.price)
    ]
    dates = [
        # Only dates written out in full: a weekday in a name ("Friday Mixer") or "every
        # Saturday" in an FAQ must not vouch for whatever date it would mean today.
        (label, values + [d for t in texts for d in extract_dates(t, now, tz, relative=False)])
        for label, values, texts in offering_values(
            lambda o: o.starts_at.astimezone(zone).date() if o.starts_at else None
        )
    ]
    times = [
        (label, values + [t for text in texts for t in extract_times(text)])
        for label, values, texts in offering_values(
            lambda o: (
                o.starts_at.astimezone(zone).time().replace(tzinfo=None) if o.starts_at else None
            )
        )
    ]
    return prices, dates, times


def _known_url(url: str, k: Knowledge) -> bool:
    # Read knowledge links with the same extractor as the reply's, and only that one, so
    # "*https://x*" in an FAQ is known as https://x and nothing looser is let through.
    return _url_key(url) in {_url_key(u) for text in k.texts() for u in extract_urls(text)}


def _known_phone(phone: str, k: Knowledge) -> bool:
    # Same rule as links: read knowledge phones with the reply's extractor only, so digits in
    # a knowledge link (www.example.com/9876543210) never vouch for a phone number.
    known = {p for text in k.texts() for p in extract_phones(text)}
    return any(_same_phone(phone, other) for other in known)


def _price_shower(k: Knowledge) -> Callable[[object], str]:
    symbols = k.settings.currency_symbols
    symbol = symbols[0] if symbols else ""
    return lambda v: f"{symbol}{_plain_number(v)}"


def _same_price(a: object, b: object) -> bool:
    return Decimal(a) == Decimal(b)


def _same(a: object, b: object) -> bool:
    return a == b


# ---------------------------------------------------------------- comparing values


def _mismatches(
    code: str,
    stated: list,
    sources: list[tuple[str, list]],
    same: Callable[[object, object], bool],
    show: Callable[[object], str],
) -> list[CheckFailure]:
    """One failure per distinct stated value that equals no value from any cited source."""
    failures = []
    allowed = [(label, _unique(values, key=show)) for label, values in sources if values]
    for value in _unique(stated, key=show):
        if any(same(value, v) for _, values in allowed for v in values):
            continue
        if allowed:
            where = "; ".join(
                f"{' or '.join(show(v) for v in values)} in {label}" for label, values in allowed
            )
            detail = f"{show(value)} doesn't match the {where}"
        else:
            detail = f"{show(value)} isn't in any cited entry"
        failures.append(CheckFailure(code, detail))
    return failures


def _url_key(url: str) -> str:
    """Links match ignoring the scheme, the host's case and a trailing slash on the path.
    Everything after the host keeps its case, and the query and fragment are kept exactly:
    payment links carry case-sensitive tokens, sometimes straight after the host
    ("https://pay.example.com?token=AbC") and sometimes ending in "/"."""
    rest = re.sub(r"^(?:https?://)", "", url, flags=re.IGNORECASE)
    host, path, tail = re.match(r"([^/?#]*)([^?#]*)(.*)", rest, flags=re.DOTALL).groups()
    return f"{host.lower()}{path.rstrip('/')}{tail}"


def _same_phone(stated: str, known: str) -> bool:
    """Digit strings are the same number when equal after dropping a leading trunk 0, or when
    one is the other with a country code of up to 3 digits in front (+91 98765 43210)."""
    a, b = stated.lstrip("0"), known.lstrip("0")
    if a == b:
        return True
    shorter, longer = sorted((a, b), key=len)
    return len(shorter) >= 8 and len(longer) - len(shorter) <= 3 and longer.endswith(shorter)


# ---------------------------------------------------------------- describing values


def _label(entry: Entry) -> str:
    if isinstance(entry, Offering):
        return entry.name
    if isinstance(entry, Faq):
        return f"the FAQ '{entry.question}'"
    return f"'{entry.title}'"


def _texts(entry: Entry) -> list[str]:
    if isinstance(entry, Offering):
        return [entry.name, entry.location or "", entry.details]
    if isinstance(entry, Faq):
        return [entry.question, entry.answer]
    return [entry.title, entry.body]


def _plain_number(value: object) -> str:
    number = Decimal(value)
    if number == number.to_integral_value():
        return str(number.to_integral_value())
    return str(number)


def _show_date(value: object) -> str:
    assert isinstance(value, date)
    if isinstance(value, NoYear):
        # Its year and weekday are guesses; show it as the reply wrote it.
        return f"{value.day} {value:%b}"
    return f"{value:%a} {value.day} {value:%b %Y}"


def _show_time(value: object) -> str:
    assert isinstance(value, time)
    hour = value.hour % 12 or 12
    minutes = f":{value.minute:02d}" if value.minute else ""
    return f"{hour}{minutes} {'AM' if value.hour < 12 else 'PM'}"


def _unique[T](items: Iterable[T], key: Callable[[T], Hashable] = lambda item: item) -> list[T]:
    seen: set[Hashable] = set()
    result = []
    for item in items:
        marker = key(item)
        if marker not in seen:
            seen.add(marker)
            result.append(item)
    return result
