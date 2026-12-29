"""What a business tells Wingman about itself, as validated objects.

Every entry a reply can cite has an id of the form ``<kind>:<id>``: ``business:about-us``,
``offering:ev1``, ``faq:parking``, ``policy:refunds``.
"""

import hashlib
import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

# A URL may contain balanced parentheses (Mumbai_(city)); an unbalanced ")" ends it,
# so "(see https://example.com/a)" and "[map](https://example.com/map)" stay clean.
_URL = re.compile(r"https?://(?:[^\s<>()\[\]\"']|\([^\s<>()\[\]\"']*\))+")
# 8 to 15 digits (the E.164 maximum). Between two digits there may be one space,
# tab or dash, optionally followed by "(" (as in "+1 (415)"), or a ")" with an
# optional separator after it. Newlines never join, so numbers listed on separate
# lines stay separate.
_PHONE = re.compile(r"(?<!\d)\+?\(?\d(?:(?:[ \t-]?\(|\)[ \t-]?|[ \t-])?\d){7,14}(?!\d)")


# Hosts an offerings_url may reach over plain http, for development.
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PrioritySettings(_Model):
    """When an open chat counts as high priority (see `core/priority.py`)."""

    # The 24-hour reply window closes within this many hours and nobody has replied.
    window_warning_hours: float = Field(default=4, gt=0, le=24)
    # The lead has waited this long for an answer.
    slow_minutes: int = Field(default=60, gt=0)


class BusinessSettings(_Model):
    name: str
    timezone: str
    currency: str
    currency_symbols: list[str]
    bot_disclosure: str
    debounce_seconds: int = 20
    # Where the offerings come from instead of offerings.yaml: an endpoint returning them as JSON.
    offerings_url: str | None = None
    priority: PrioritySettings = Field(default_factory=PrioritySettings)

    @field_validator("offerings_url")
    @classmethod
    def _safe_offerings_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None  # left blank, as in `offerings_url: ""`: offerings come from the file
        value = value.strip()
        try:
            parts = urlsplit(value)
            host = parts.hostname
        except ValueError:
            host = None
            parts = None
        if parts is not None and host and parts.scheme == "https":
            return value
        if parts is not None and parts.scheme == "http" and host in LOCAL_HOSTS:
            return value
        raise ValueError(
            f"'{value}' must start with https:// (http:// is allowed only for localhost)"
        )

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(
                f"'{value}' is not a known timezone; use a name like 'Asia/Kolkata'"
            ) from None
        return value

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


class Offering(_Model):
    id: str
    name: str
    status: Literal["current", "upcoming", "past"]
    starts_at: datetime | None = None
    location: str | None = None
    price: Decimal | None = None
    payment_link: str | None = None
    details: str = ""


# WhatsApp's limits on reply buttons in a normal (session) message: knowledge/check.py holds an
# FAQ to them, and the Cloud API channel refuses a send that breaks them.
MAX_BUTTONS = 3
MAX_BUTTON_TITLE = 20


class Faq(_Model):
    id: str
    question: str
    answer: str
    # Tap buttons sent with a reply that cites this FAQ (BW-94), e.g. call slots. A tapped button
    # comes back as the lead's text message. Titles are stripped of surrounding spaces.
    buttons: list[str] = []

    @field_validator("buttons")
    @classmethod
    def _strip_buttons(cls, value: list[str]) -> list[str]:
        return [title.strip() for title in value]


class Section(_Model):
    id: str
    title: str
    body: str


class Category(_Model):
    id: str
    # What the owner sees, e.g. "Date and venue". Left out, it comes from the id.
    name: str | None = None
    description: str
    sensitive: bool = False

    @property
    def label(self) -> str:
        return self.name or self.id.replace("_", " ").replace("-", " ").capitalize()


Entry = Offering | Faq | Section

# What a template is for (templates.yaml, BW-65): filled in by the owner or the setup agent.
TemplatePurpose = Literal[
    "welcome", "payment_link", "confirmation", "reminder", "follow_up", "thank_you", "other"
]
# Where a template variable's value comes from when Wingman sends it (phase 4). `given`: whoever
# sends it supplies the value (a ticket number, a tracking link).
ValueSource = Literal[
    "lead.name",
    "lead.phone",
    "business.name",
    "offering.name",
    "offering.date",
    "offering.time",
    "offering.location",
    "offering.price",
    "offering.payment_link",
    "given",
]
# Meta's own statuses, folded to the ones that matter here; `missing`: listed in the file but not
# on the WhatsApp account at the last refresh.
TemplateStatus = Literal["approved", "pending", "rejected", "paused", "disabled", "missing"]
TemplateCategory = Literal["marketing", "utility", "authentication"]

# {{1}}, or a named parameter such as {{first_name}}.
PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


class TemplateButton(_Model):
    # Meta's button type, lower case: quick_reply, url, phone_number, copy_code, otp, flow, ...
    type: str
    text: str = ""
    url: str | None = None
    phone_number: str | None = None


class TemplateVariable(_Model):
    # Where the placeholder is: "header", "body", or "button N" (the Nth button, from 1).
    part: str = Field(pattern=r"^(header|body|button [1-9][0-9]*)$")
    # "1" for {{1}}, or the name of a named parameter.
    key: str
    example: str = ""
    source: ValueSource | None = None


# Header formats sent as a link to the file (BW-109).
MEDIA_HEADERS = ("image", "video", "document")


class Template(_Model):
    name: str
    language: str
    status: TemplateStatus
    category: TemplateCategory
    # Meta's id for the template, when it was read from the account.
    meta_id: str | None = None
    purpose: TemplatePurpose | None = None
    # text, image, video, document or location; None when there is no header.
    header_format: str | None = None
    # The owner's link to the image, video or document sent in a media header (BW-109): Meta
    # refuses a send that leaves it out. Kept by a refresh, like the purpose.
    header_media: str | None = Field(default=None, pattern=r"^https://\S+$")
    header: str = ""
    body: str
    footer: str = ""
    buttons: list[TemplateButton] = Field(default_factory=list)
    variables: list[TemplateVariable] = Field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.name} ({self.language})"

    @property
    def media_header(self) -> str | None:
        """ "image", "video" or "document" when the header is one, else None."""
        return self.header_format if self.header_format in MEDIA_HEADERS else None

    def part_text(self, part: str) -> str | None:
        """The text a variable's `part` points at, or None if there is no such part."""
        if part == "header":
            return self.header
        if part == "body":
            return self.body
        index = int(part.removeprefix("button ")) - 1
        if index >= len(self.buttons):
            return None
        return self.buttons[index].url or ""


# The conversion path (path.yaml, BW-66): defined and checked in phase 3, acted on in phase 4.

# Events every business has. A stage may also start on one of the business's own events, listed
# under `events` in path.yaml (sent by its system through the events API in phase 4).
BUILTIN_EVENTS = (
    "first_message",  # the lead's first message
    "template_sent",  # the previous stage's template went out
    "outcome_positive",  # the previous stage, a human step, went well
    "payment_received",
    "cancelled",
)
# The built-in events a business's own system tells Wingman about (the events API, BW-73). The
# others Wingman sees for itself.
SYSTEM_EVENTS = ("payment_received", "cancelled")
# The offering facts a lead must have seen before a stage, and the offering field each needs.
REQUIRED_FACTS = {
    "offering.name": "name",
    "offering.date": "starts_at",
    "offering.time": "starts_at",
    "offering.location": "location",
    "offering.price": "price",
    "offering.payment_link": "payment_link",
    "offering.details": "details",
}
RequiredFact = Literal[
    "offering.name",
    "offering.date",
    "offering.time",
    "offering.location",
    "offering.price",
    "offering.payment_link",
    "offering.details",
]
_NAME = r"^[a-z0-9][a-z0-9_]*$"


SignalKind = Annotated[str, StringConstraints(pattern=_NAME, max_length=16)]


class SignalDef(_Model):
    """A signal the drafter reports (signals.yaml, BW-75): what the lead's messages show about
    where they are, such as ready_to_book or asked_price."""

    id: str = Field(pattern=_NAME, max_length=32)
    # What the owner sees, e.g. "Ready to book". Left out, it comes from the id.
    name: str | None = None
    # What it means, for the model.
    description: str = Field(min_length=1)
    # What the signal is about, when it carries one (objection: price, timing, safety, other).
    kinds: list[SignalKind] = Field(default_factory=list)

    @property
    def label(self) -> str:
        return self.name or self.id.replace("_", " ").capitalize()


# The signals a business has when it has no signals.yaml: the ones Wingman always reported.
BUILTIN_SIGNALS = (
    SignalDef(
        id="interested",
        name="Interested",
        description="wants to know more or come",
    ),
    SignalDef(
        id="ready_to_book",
        name="Ready to book",
        description="asks how to pay, wants to reserve or sign up now",
    ),
    SignalDef(
        id="objection",
        name="Objection",
        description="a reason holding them back",
        kinds=["price", "timing", "safety", "other"],
    ),
    SignalDef(
        id="not_interested",
        name="Not interested",
        description="declines or says not now",
    ),
    SignalDef(
        id="asked_for_a_person",
        name="Asked for a person",
        description="wants to talk to a human",
    ),
    SignalDef(
        id="wants_a_call",
        name="Wants a call",
        description="asks for a phone call",
    ),
)


# Interest (rules.yaml, BW-76): rules turn a lead's current signals, and when it last wrote, into
# a level with reasons. The model only reports signals; the rules decide.
InterestLevel = Literal["warm", "cool", "cold"]


class RuleWhen(_Model):
    """When a rule matches. Every condition given must hold."""

    # Any of these signals is among the lead's current ones.
    signals: list[str] = Field(default_factory=list)
    # All of these are.
    all_signals: list[str] = Field(default_factory=list)
    # None of these is.
    without: list[str] = Field(default_factory=list)
    # Only signals the lead said outright count for `signals` and `all_signals`.
    strength: Literal["clear"] | None = None
    # The lead's last message is at most this many days old.
    wrote_within_days: float | None = Field(default=None, gt=0)
    # The lead hasn't written for at least this many days.
    quiet_for_days: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _says_something(self) -> "RuleWhen":
        if not (
            self.signals
            or self.all_signals
            or self.without
            or self.wrote_within_days
            or self.quiet_for_days
        ):
            raise ValueError(
                "say when it matches: signals, all_signals, without, wrote_within_days or "
                "quiet_for_days"
            )
        if self.strength and not (self.signals or self.all_signals):
            raise ValueError("strength applies to signals or all_signals; name some")
        return self

    @property
    def named(self) -> list[str]:
        return list(dict.fromkeys([*self.signals, *self.all_signals, *self.without]))


class InterestRule(_Model):
    level: InterestLevel
    # Why, in plain words the owner reads on the Desk.
    reason: str = Field(min_length=1)
    when: RuleWhen


class Otherwise(_Model):
    level: InterestLevel
    reason: str = Field(min_length=1)


class InterestRules(_Model):
    """Checked in order: the first rule that matches decides the level, and every matching rule
    of that level gives its reason. No rule matching: `otherwise`."""

    rules: list[InterestRule] = Field(default_factory=list)
    otherwise: Otherwise

    @property
    def version(self) -> str:
        """Changes whenever a rule does (not with comments or layout): stored with every interest
        snapshot, so results can be compared between rule versions."""
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()[:12]


# The rules a business has when it has no rules.yaml, over the built-in signals.
BUILTIN_RULES = InterestRules(
    rules=[
        InterestRule(
            level="cold",
            reason="Hasn't written in two weeks",
            when=RuleWhen(quiet_for_days=14),
        ),
        InterestRule(
            level="warm",
            reason="Asked how to pay or to book",
            when=RuleWhen(signals=["ready_to_book"]),
        ),
        InterestRule(
            level="warm",
            reason="Asked for a call",
            when=RuleWhen(signals=["wants_a_call"]),
        ),
        InterestRule(
            level="cold",
            reason="Said no or not now",
            when=RuleWhen(signals=["not_interested"]),
        ),
        InterestRule(
            level="warm",
            reason="Clearly interested and wrote this week",
            when=RuleWhen(signals=["interested"], strength="clear", wrote_within_days=7),
        ),
    ],
    otherwise=Otherwise(level="cool", reason="Nothing yet shows strong interest either way"),
)


class StageStart(_Model):
    """When a lead enters a stage: when it shows any of `signals`, or on one `event`."""

    signals: list[str] = Field(default_factory=list)
    event: str | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> "StageStart":
        if self.signals and self.event:
            raise ValueError("say either signals or event, not both")
        if not self.signals and not self.event:
            raise ValueError("say when it starts: signals or an event")
        return self


class Stage(_Model):
    id: str = Field(pattern=_NAME)
    name: str
    # human: a person does it (a call); assistant: Wingman proposes it (send the payment link).
    kind: Literal["human", "assistant"]
    when: StageStart
    # A template name in templates.yaml; phase 4 picks the language.
    template: str | None = None
    # Facts the lead must have seen before this stage.
    required_facts: list[RequiredFact] = Field(default_factory=list)


class AdLink(_Model):
    """A click-to-WhatsApp ad: a lead who arrives from it is about this offering."""

    ad_id: str
    offering: str


class ConversionPath(_Model):
    # close: Wingman sends the last message; handoff: a person takes over at the end.
    ending: Literal["handoff", "close"]
    # Sending this template marks the lead as converted.
    confirmation_template: str
    stages: list[Stage] = Field(min_length=1)
    # The business's own events, beyond BUILTIN_EVENTS.
    events: list[str] = Field(default_factory=list)
    ads: list[AdLink] = Field(default_factory=list)

    @property
    def template_names(self) -> list[str]:
        """Every template the path sends, the confirmation template included, in path order."""
        sent = [s.template for s in self.stages if s.template is not None]
        return list(dict.fromkeys([*sent, self.confirmation_template]))


class Knowledge(_Model):
    settings: BusinessSettings
    business: list[Section]
    offerings: list[Offering]
    faqs: list[Faq]
    policies: list[Section]
    categories: list[Category]
    version: str
    # templates.yaml is optional: a business that never sends templates has none.
    templates: list[Template] = Field(default_factory=list)
    # path.yaml is optional too: no file, no conversion path yet.
    path: ConversionPath | None = None
    # signals.yaml is optional: no file, the built-in signals.
    signals: list[SignalDef] = Field(default_factory=lambda: list(BUILTIN_SIGNALS))
    # rules.yaml is optional too: None means the built-in rules (`interest_rules`).
    rules: InterestRules | None = None

    @property
    def interest_rules(self) -> InterestRules:
        return self.rules if self.rules is not None else BUILTIN_RULES

    def signal(self, signal_id: str) -> SignalDef | None:
        return next((s for s in self.signals if s.id == signal_id), None)

    @property
    def offerings_source(self) -> str:
        """Where the offerings came from, as problems about them name it."""
        return "offerings API" if self.settings.offerings_url else "offerings.yaml"

    def _entries(self) -> dict[str, Entry]:
        entries: dict[str, Entry] = {}
        for kind, items in (
            ("business", self.business),
            ("offering", self.offerings),
            ("faq", self.faqs),
            ("policy", self.policies),
        ):
            for item in items:
                entries[f"{kind}:{item.id}"] = item
        return entries

    def entry_ids(self) -> set[str]:
        return set(self._entries())

    def entry(self, entry_id: str) -> Entry | None:
        return self._entries().get(entry_id)

    def category(self, category_id: str) -> Category | None:
        return next((c for c in self.categories if c.id == category_id), None)

    def texts(self) -> list[str]:
        """Every piece of free text in the knowledge, where links and phones can appear."""
        texts: list[str] = [self.settings.bot_disclosure]
        for section in self.business + self.policies:
            texts += [section.title, section.body]
        for offering in self.offerings:
            texts += [offering.name, offering.location or "", offering.details]
            texts.append(offering.payment_link or "")
        for faq in self.faqs:
            texts += [faq.question, faq.answer]
        return texts

    def known_urls(self) -> set[str]:
        urls: set[str] = set()
        for text in self.texts():
            urls.update(match.rstrip(".,;:!?") for match in _URL.findall(text))
        return urls

    def known_phones(self) -> set[str]:
        """Phone numbers anywhere in the knowledge, as digits only."""
        phones: set[str] = set()
        for text in self.texts():
            for match in _PHONE.findall(_URL.sub(" ", text)):
                phones.add(re.sub(r"\D", "", match))
        return phones


class KnowledgeError(Exception):
    """Everything wrong with a knowledge folder, one plain-language line per problem."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__(
            "Problems in the knowledge folder:\n" + "\n".join(f"- {e}" for e in errors)
        )
