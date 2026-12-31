"""Drafting a missing template (BW-69): one Claude call writes a template for a gap.

The model gets the purpose, business.md (for the tone), the offerings and the existing templates
in its first turn, and records the draft with `record_draft`. A draft that breaks Meta's rules
(`drafts.check_draft`) goes back once with the problems; the second is kept whatever its problems,
which the owner sees with it. Regenerating sends the previous draft and the owner's note. Like the
setup agent, a refusal or an API error comes back in ``error``, never as an exception.
"""

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import anthropic
from pydantic import ValidationError

from wingman_leads.assistant.claude import PaidBy, payer
from wingman_leads.assistant.models import DraftingChoice
from wingman_leads.knowledge.loader import OFFERINGS_FILE, FolderFiles
from wingman_leads.setup_agent.agent import _add_usage, _request, _result, list_price
from wingman_leads.setup_agent.drafts import COST_NOTE, Draft, check_draft
from wingman_leads.setup_agent.prompt import SOURCES_LIST
from wingman_leads.setup_agent.proposal import current_templates

log = logging.getLogger(__name__)

DRAFT_PROMPT_VERSION = "draft-v1"
ATTEMPTS = 2
MAX_TURNS = 3

PURPOSES = {
    "welcome": "the first message to a new lead, sent when they write in or reply to an ad",
    "payment_link": "asks the lead to pay, with the payment link and the price",
    "confirmation": "confirms an order or booking once it is paid",
    "thank_you": "thanks the customer after the purchase or visit",
    "reminder": "reminds a customer of what they booked, shortly before the date",
    "follow_up": "nudges a lead who went quiet before buying",
}

DRAFT_TOOLS: list[dict[str, Any]] = [
    {
        "name": "record_draft",
        "description": (
            "Record the template draft. It is checked against Meta's template rules; problems "
            "come back as an error to fix once."
        ),
        "input_schema": Draft.tool_schema(),
        "strict": True,
    }
]

SYSTEM_PROMPT = f"""\
You write WhatsApp message templates for a small business. A template is a message Meta \
approves in advance so the business can send it at any time, even after the 24-hour chat window \
closes. You write one template for one purpose, in the business's own tone, and call \
record_draft once with it. The owner edits and approves it before anything is sent to Meta.

# The draft

- name: lowercase letters, numbers and underscores, new (not one of the existing templates), \
saying what it is (booking_confirmation, order_thank_you).
- language: Meta's code for the language the business writes in (en, en_US, hi).
- category: `utility` for a message about something the customer already started (their order, \
booking or payment: payment link, confirmation, reminder); `marketing` for anything that \
promotes, welcomes, re-engages or invites them back. If in doubt, marketing: Meta re-categorises \
utility templates that promote. category_reason: one sentence for the owner.
- header: optional short title, at most 60 characters, at most one variable; "" for none.
- body: the message, at most 1024 characters but usually two to four short sentences. Sound like \
business.md. No variable at the very start or end of the body.
- footer: optional, at most 60 characters, no variables; "" for none.
- buttons: up to 10; quick_reply for short answers (at most 25 characters each), url (https://, \
at most 2, a variable only at the end of the link), phone_number (+ and country code, at most 1).
- Variables: {{{{1}}}}, {{{{2}}}}, ... numbered in order in each part, with no gaps. For each one \
give its part (header, body, or "button N" for the Nth button's link), key ("1"), an example \
value and its source: {SOURCES_LIST}. Use `given` for a value only known when sending \
(a ticket number, a tracking link).

Use only facts from the business's files: don't invent prices, places, offers or links. Where \
a value changes per lead or per offering, use a variable. If the owner left a note on an \
earlier draft, follow it.

{COST_NOTE}
"""


@dataclass
class DraftRun:
    purpose: str
    model: str
    effort: str
    prompt_version: str = DRAFT_PROMPT_VERSION
    draft: dict | None = None
    problems: list[str] = field(default_factory=list)
    attempts: int = 0
    error: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # Each Claude response's usage (`core.spend.response_usage`), for the spend ledger.
    calls: list[dict] = field(default_factory=list)
    # Whose key they were made with (BW-125).
    paid_by: PaidBy = "host"

    @property
    def cost_usd(self) -> float | None:
        return list_price(self)


def existing_names(files: FolderFiles) -> list[str]:
    return sorted({t.name for t in current_templates(files)})


def draft_template(
    client: anthropic.Anthropic,
    choice: DraftingChoice,
    files: FolderFiles,
    purpose: str,
    offerings_json: bytes | None = None,
    *,
    previous: dict | None = None,
    note: str | None = None,
) -> DraftRun:
    run = DraftRun(purpose=purpose, model=choice.model, effort=choice.effort, paid_by=payer(client))
    taken = existing_names(files)
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": _turn(files, purpose, offerings_json, previous, note)}
    ]
    request = _request(choice, SYSTEM_PROMPT, DRAFT_TOOLS)

    for _ in range(MAX_TURNS):
        try:
            response = client.beta.messages.create(**request, messages=messages)
        except anthropic.APIError as e:
            run.error = f"api_error: {type(e).__name__}"
            log.warning("template draft failed: %s", run.error)
            return run
        _add_usage(run, response)
        run.model = getattr(response, "model", None) or run.model
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            run.error = f"refusal: {category}" if category else "refusal"
            return run
        calls = [b for b in response.content if b.type == "tool_use"]
        if not calls:
            run.error = "no_draft"
            return run

        messages.append({"role": "assistant", "content": response.content})
        results = []
        done = False
        for call in calls:
            if call.name != "record_draft" or done:
                results.append(_result(call.id, "Call record_draft once.", error=True))
                continue
            run.attempts += 1
            last = run.attempts >= ATTEMPTS
            try:
                draft = Draft.model_validate(call.input or {})
                problems = check_draft(draft, taken)
            except ValidationError as exc:
                draft, problems = None, [f"{e['loc']}: {e['msg']}" for e in exc.errors()]
            if problems and not last:
                text = "The draft breaks these rules. Fix them and record it again:\n- "
                results.append(_result(call.id, text + "\n- ".join(problems), error=True))
                continue
            run.draft = draft.model_dump() if draft is not None else None
            run.problems = problems
            done = True
            results.append(_result(call.id, "Recorded.", error=False))
        if done:
            return run
        messages.append({"role": "user", "content": results})

    run.error = "too_many_turns"
    return run


def _turn(
    files: FolderFiles,
    purpose: str,
    offerings_json: bytes | None,
    previous: dict | None,
    note: str | None,
) -> str:
    def text(name: str) -> str:
        raw = files.raw.get(name)
        return raw.decode("utf-8", errors="replace") if raw is not None else "(none)"

    offerings = (
        offerings_json.decode("utf-8", errors="replace")
        if files.raw.get(OFFERINGS_FILE) is None and offerings_json is not None
        else text(OFFERINGS_FILE)
    )
    templates = [
        {"name": t.name, "language": t.language, "category": t.category, "body": t.body}
        for t in current_templates(files)
    ]
    parts = [
        f"Write a template for this purpose: {purpose} ({PURPOSES.get(purpose, purpose)}).",
        f'<file name="business.md">\n{text("business.md")}\n</file>',
        f'<file name="offerings">\n{offerings}\n</file>',
        "Existing templates (don't reuse their names; match their language and tone):\n"
        + json.dumps(templates, ensure_ascii=False, indent=1),
    ]
    if previous is not None:
        parts.append("The previous draft:\n" + json.dumps(previous, ensure_ascii=False, indent=1))
    if note:
        parts.append(f"The owner's note on it: {note}")
    return "\n\n".join(parts)
