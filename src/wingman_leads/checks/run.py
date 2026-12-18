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
    extract_amounts,
    extract_dates,
    extract_phones,
    extract_times,
    extract_urls,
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
    failures: list[CheckFailure] = []

    cited: list[Entry] = []
    for entry_id in _unique(draft.citations):
        entry = k.entry(entry_id)
        if entry is None:
            failures.append(
                CheckFailure(
                    UNKNOWN_CITATION, f"Cites {entry_id}, which isn't in the knowledge files"
                )
            )
        else:
            cited.append(entry)

    for category_id in _unique(draft.categories):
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
    symbol = symbols[0] if symbols else ""
    sources = [(_label(e), e, _texts(e)) for e in cited]

    def offering_values(read: Callable[[Offering], object]) -> list[tuple[str, list]]:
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
    failures += _mismatches(
        PRICE_MISMATCH,
        extract_amounts(draft.reply, symbols),
        prices,
        same=lambda a, b: Decimal(a) == Decimal(b),
        show=lambda v: f"{symbol}{_plain_number(v)}",
    )

    zone = k.settings.zone
    dates = [
        # Only dates written out in full: a weekday in a name ("Friday Mixer") or "every
        # Saturday" in an FAQ must not vouch for whatever date it would mean today.
        (label, values + [d for t in texts for d in extract_dates(t, now, tz, relative=False)])
        for label, values, texts in offering_values(
            lambda o: o.starts_at.astimezone(zone).date() if o.starts_at else None
        )
    ]
    failures += _mismatches(
        DATE_MISMATCH,
        extract_dates(draft.reply, now, tz),
        dates,
        same=lambda a, b: a == b,
        show=_show_date,
    )

    times = [
        (label, values + [t for text in texts for t in extract_times(text)])
        for label, values, texts in offering_values(
            lambda o: (
                o.starts_at.astimezone(zone).time().replace(tzinfo=None) if o.starts_at else None
            )
        )
    ]
    failures += _mismatches(
        TIME_MISMATCH,
        extract_times(draft.reply),
        times,
        same=lambda a, b: a == b,
        show=_show_time,
    )

    # Read knowledge links with the same extractor as the reply's, and only that one, so
    # "*https://x*" in an FAQ is known as https://x and nothing looser is let through.
    known_urls = {_url_key(u) for text in k.texts() for u in extract_urls(text)}
    for url in _unique(extract_urls(draft.reply), key=_url_key):
        if _url_key(url) not in known_urls:
            failures.append(CheckFailure(UNKNOWN_URL, f"{url} isn't in the knowledge files"))

    # Same rule as links: read knowledge phones with the reply's extractor only, so digits in
    # a knowledge link (www.example.com/9876543210) never vouch for a phone number.
    known_phones = {p for text in k.texts() for p in extract_phones(text)}
    for phone in _unique(extract_phones(draft.reply)):
        if not any(_same_phone(phone, known) for known in known_phones):
            failures.append(CheckFailure(UNKNOWN_PHONE, f"{phone} isn't in the knowledge files"))

    return failures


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
