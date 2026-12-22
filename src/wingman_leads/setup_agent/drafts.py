"""A new template drafted for a gap (BW-69), and Meta's rules for one.

The setup agent drafts a template for each missing purpose; the owner edits, regenerates,
approves or throws it away on the Setup page. `check_draft` applies the rules Meta enforces when a
template is submitted, so the owner never shapes a draft Meta would refuse: name format, length
limits, variables numbered in order with no gaps and not at the very start or end of the body,
an example and a source for every variable, and button limits. Each broken rule is one sentence.

`meta_payload` is the draft in the shape of Meta's create-template request, for owners who submit
templates their own way and for submitting it from Wingman later (BW-70).
"""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

from wingman_leads.knowledge.models import PLACEHOLDER, ValueSource

NAME = re.compile(r"^[a-z0-9_]{1,512}$")
LANGUAGE = re.compile(r"^[a-z]{2,3}(_[A-Z]{2})?$")
PHONE = re.compile(r"^\+[1-9][0-9]{6,14}$")
LIMITS = {"header": 60, "body": 1024, "footer": 60}
BUTTON_TEXT = 25
MAX_BUTTONS = 10
MAX_URL_BUTTONS = 2
MAX_PHONE_BUTTONS = 1
URL_LENGTH = 2000

COST_NOTE = (
    "Meta decides the category when it reviews the template and may change it (for example "
    "utility to marketing). The category sets what each message costs: marketing messages cost "
    "more than utility ones, and utility messages sent while a chat is open are free."
)


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DraftButton(_Input):
    type: Literal["quick_reply", "url", "phone_number"]
    text: str
    url: str | None
    phone_number: str | None


class DraftVariable(_Input):
    part: str  # "header", "body" or "button N"
    key: str
    example: str
    source: ValueSource | None


class Draft(_Input):
    """A template draft, as the agent records it and the owner edits it. Every field is required,
    so the tool schema can be strict; an empty header or footer is ""."""

    name: str
    language: str
    category: Literal["utility", "marketing"]
    category_reason: str
    header: str
    body: str
    footer: str
    buttons: list[DraftButton]
    variables: list[DraftVariable]

    @classmethod
    def tool_schema(cls) -> dict:
        schema = cls.model_json_schema()
        for node in [schema, *schema.get("$defs", {}).values()]:
            node["required"] = list(node.get("properties", {}))
            node["additionalProperties"] = False
        return schema

    def parts(self) -> dict[str, str]:
        """Each part that can hold variables, and its text."""
        found = {"header": self.header, "body": self.body}
        for i, b in enumerate(self.buttons, start=1):
            if b.type == "url" and b.url:
                found[f"button {i}"] = b.url
        return found


def placeholders(text: str) -> list[str]:
    """The keys of the placeholders in `text`, in order of first appearance."""
    seen: list[str] = []
    for m in PLACEHOLDER.finditer(text or ""):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def check_draft(draft: Draft, existing: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Every rule the draft breaks, as sentences for the owner (and the agent)."""
    problems: list[str] = []
    if not NAME.match(draft.name):
        problems.append(
            "name: use only lowercase letters, numbers and underscores, at most 512 "
            "(e.g. booking_thank_you)"
        )
    elif draft.name in existing:
        problems.append(f"name: {draft.name} already exists in templates.yaml; choose another")
    if not LANGUAGE.match(draft.language):
        problems.append("language: use Meta's language code, such as en, en_US or hi")

    if not draft.body.strip():
        problems.append("body: write the message")
    for part, limit in LIMITS.items():
        text = getattr(draft, part)
        if len(text) > limit:
            problems.append(f"{part}: {len(text)} characters; Meta allows at most {limit}")
    if placeholders(draft.footer):
        problems.append("footer: a footer can't have variables")
    if len(placeholders(draft.header)) > 1:
        problems.append("header: a header can have at most one variable")
    body = draft.body.strip()
    if body and (PLACEHOLDER.match(body) or _ends(body)):
        problems.append(
            "body: a variable can't be at the very start or end of the message; "
            "add words before or after it"
        )

    problems += _numbering(draft)
    problems += _variables(draft)
    problems += _buttons(draft)
    return problems


def _ends(body: str) -> bool:
    found = list(PLACEHOLDER.finditer(body))
    return bool(found) and found[-1].end() == len(body)


def _numbering(draft: Draft) -> list[str]:
    problems = []
    for part, text in draft.parts().items():
        keys = placeholders(text)
        if keys != [str(i) for i in range(1, len(keys) + 1)]:
            found = ", ".join("{{" + k + "}}" for k in keys)
            problems.append(
                f"{part}: number the variables {{{{1}}}}, {{{{2}}}}, ... in order with no gaps; "
                f"found {found}"
            )
    return problems


def _variables(draft: Draft) -> list[str]:
    problems = []
    parts = draft.parts()
    given = {(v.part, v.key): v for v in draft.variables}
    for part, text in parts.items():
        for key in placeholders(text):
            v = given.get((part, key))
            label = f"{part} {{{{{key}}}}}"
            if v is None:
                problems.append(f"{label}: say where its value comes from and give an example")
                continue
            if not v.example.strip():
                problems.append(f"{label}: give an example value")
            if v.source is None:
                problems.append(f"{label}: say where its value comes from")
    for (part, key), _ in given.items():
        if key not in placeholders(parts.get(part, "")):
            problems.append(f"{part} {{{{{key}}}}}: there is no {{{{{key}}}}} in the {part}")
    return problems


def _buttons(draft: Draft) -> list[str]:
    problems = []
    buttons = draft.buttons
    if len(buttons) > MAX_BUTTONS:
        problems.append(f"buttons: {len(buttons)} buttons; Meta allows at most {MAX_BUTTONS}")
    if sum(b.type == "url" for b in buttons) > MAX_URL_BUTTONS:
        problems.append(f"buttons: at most {MAX_URL_BUTTONS} website buttons")
    if sum(b.type == "phone_number" for b in buttons) > MAX_PHONE_BUTTONS:
        problems.append(f"buttons: at most {MAX_PHONE_BUTTONS} call button")
    for i, b in enumerate(buttons, start=1):
        label = f"button {i}"
        if not b.text.strip():
            problems.append(f"{label}: give the button a label")
        elif len(b.text) > BUTTON_TEXT:
            problems.append(f"{label}: {len(b.text)} characters; at most {BUTTON_TEXT}")
        if b.type == "url":
            url = b.url or ""
            if not url.startswith("https://") or len(url) > URL_LENGTH:
                problems.append(f"{label}: the link must start with https:// (at most 2000)")
            found = list(PLACEHOLDER.finditer(url))
            if len(found) > 1 or (found and found[0].end() != len(url)):
                problems.append(f"{label}: a link can have one variable, at the end of the link")
        if b.type == "phone_number" and not PHONE.match(b.phone_number or ""):
            problems.append(
                f"{label}: give the phone number in international format, such as +919876543210"
            )
    return problems


def meta_payload(draft: Draft) -> dict:
    """The draft as Meta's create-template request body."""
    examples = {(v.part, v.key): v.example for v in draft.variables}

    def filled(part: str, text: str) -> str:
        return PLACEHOLDER.sub(lambda m: examples.get((part, m.group(1)), m.group(0)), text)

    components: list[dict] = []
    if draft.header:
        header: dict = {"type": "HEADER", "format": "TEXT", "text": draft.header}
        keys = placeholders(draft.header)
        if keys:
            header["example"] = {"header_text": [examples.get(("header", k), "") for k in keys]}
        components.append(header)
    body: dict = {"type": "BODY", "text": draft.body}
    keys = placeholders(draft.body)
    if keys:
        body["example"] = {"body_text": [[examples.get(("body", k), "") for k in keys]]}
    components.append(body)
    if draft.footer:
        components.append({"type": "FOOTER", "text": draft.footer})
    if draft.buttons:
        buttons = []
        for i, b in enumerate(draft.buttons, start=1):
            if b.type == "quick_reply":
                buttons.append({"type": "QUICK_REPLY", "text": b.text})
            elif b.type == "phone_number":
                buttons.append(
                    {"type": "PHONE_NUMBER", "text": b.text, "phone_number": b.phone_number}
                )
            else:
                entry = {"type": "URL", "text": b.text, "url": b.url}
                if placeholders(b.url or ""):
                    entry["example"] = [filled(f"button {i}", b.url or "")]
                buttons.append(entry)
        components.append({"type": "BUTTONS", "buttons": buttons})
    return {
        "name": draft.name,
        "language": draft.language,
        "category": draft.category.upper(),
        "components": components,
    }


def variable_rows(draft: Draft) -> list[DraftVariable]:
    """A row for every placeholder in the draft, in order, with what the draft says about it;
    so a placeholder the owner just typed gets a row to fill in."""
    given = {(v.part, v.key): v for v in draft.variables}
    rows = []
    for part, text in draft.parts().items():
        for key in placeholders(text):
            rows.append(
                given.get((part, key)) or DraftVariable(part=part, key=key, example="", source=None)
            )
    return rows
