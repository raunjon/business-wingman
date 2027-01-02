"""The API's OpenAPI document, finished for an outside developer (BW-92).

`finish` groups every operation under its area (a tag, in the order the README uses) and gives
each JSON request body and response an `example`. The examples are built from the operation's
own schema, with values chosen by field name (a lead's id, a message's text, a time), so they
always match what the route takes and returns; `tests/web/test_api_docs.py` checks each against
its schema and the document against the OpenAPI specification.
"""

import re
from typing import Any

# (tag, description, path prefixes), in the README's order. The first matching prefix wins.
AREAS: list[tuple[str, str, tuple[str, ...]]] = [
    (
        "Keys and usage",
        "What each API key has used: calls and Claude spend. Keys are made on the Settings page.",
        ("/api/usage",),
    ),
    (
        "Messages",
        "Messages your system received or sent, and their delivery reports.",
        ("/api/messages",),
    ),
    (
        "Approvals",
        "Drafts waiting for a person: read, send, reply instead or mark handled.",
        ("/api/drafts",),
    ),
    (
        "Leads",
        "Leads, their stage, offering, events, outcomes, conversions, call brief and templates.",
        ("/api/leads",),
    ),
    (
        "Knowledge",
        "The knowledge files: read, change, versions, reload and the template list; the "
        "offerings your system sends.",
        ("/api/knowledge", "/api/offerings"),
    ),
    (
        "Setup",
        "The setup agent's runs and proposals, and template drafts for Meta.",
        ("/api/setup",),
    ),
    (
        "Settings",
        "How Wingman behaves: automatic sending, drafting, the reply wait, WhatsApp.",
        ("/api/settings",),
    ),
    (
        "Your system",
        "Where replies to relay leads and events go, and the secrets that sign them.",
        ("/api/integration",),
    ),
    (
        "Metrics",
        "The Overview's numbers and the outgoing events (EVENTS_URL) still waiting or dead.",
        ("/api/metrics", "/api/events"),
    ),
    (
        "Admin",
        "For the host, with its admin key: make, change, suspend and resume workspaces, make "
        "and revoke their keys, and see what each spent on Claude.",
        ("/api/admin",),
    ),
]

_METHODS = {"get", "post", "put", "patch", "delete"}

# Values by field name, for a realistic example. Each still has to fit its schema; one that
# doesn't is replaced by a plain value of the schema's type.
_BY_NAME: dict[str, Any] = {
    "external_lead_id": "+919810000001",
    "external_message_id": "crm-msg-4471",
    "external_event_id": "crm-evt-118",
    "external_outcome_id": "crm-call-52",
    "external_send_id": "crm-tpl-907",
    "external_id": "+919810000001",
    "phone": "+919810000001",
    "phone_number": "+919810000001",
    "display_phone_number": "+91 98100 00000",
    "display_name": "Asha",
    "name": "Asha",
    "verified_name": "EventCo",
    "body": "How much is the Saturday mixer?",
    "text": "Saturday's mixer is ₹1500, drinks included.",
    "reply": "Saturday's mixer is ₹1500, drinks included.",
    "final_text": "Saturday's mixer is ₹1500, drinks included.",
    "buttons": ["11 AM – 3 PM", "3 – 6 PM", "6 – 9 PM"],
    "quote": "how do I pay",
    "line": "Hi Asha, you asked about paying for Saturday: shall I send the link?",
    "notes": "Prefers a call after 6 pm.",
    "message": "What went wrong, in a plain sentence.",
    "code": "not_found",
    "decided_by": "crm",
    "by": "crm",
    "channel": "whatsapp",
    "offering_id": "ev1",
    "offering": "Saturday Mixer, Bandra",
    "category": "price",
    "categories": ["price"],
    "category_id": "price",
    "stage": "payment",
    "stage_name": "Payment link",
    "template": "event_payment_link",
    "language": "en",
    "model": "claude-haiku-5-5",
    "effort": "low",
    "mode": "approval",
    "file": "faqs.yaml",
    "url": "https://example.com/webhooks/wingman",
    "webhook_url": "https://wingman.example.com/webhooks/whatsapp",
    "payment_link": "https://pay.example.com/l/ev1",
    "knowledge_version": "k-3f9a2c1d",
    "version": "k-3f9a2c1d",
    "revision": "a41f0c",
    "label": "Saturday Mixer, Bandra",
    "reason": "Asked to pay",
    "seconds": 30,
    "cost_usd": "0.0123",
    "quality_rating": "GREEN",
    "last_error": "HTTP 503",
    "ad_id": "120210000000001",
    "source": "ad",
}
_TIME = "2026-12-23T10:30:00Z"
_DATE = "2026-12-23"


def finish(document: dict) -> dict:
    """Tag and give examples to every operation, in place; returns the document."""
    used = []
    for path, item in document.get("paths", {}).items():
        for method, operation in item.items():
            if method not in _METHODS:
                continue
            tag = area_of(path)
            operation["tags"] = [tag]
            if tag not in used:
                used.append(tag)
            _examples(document, operation)
    document["tags"] = [
        {"name": tag, "description": description} for tag, description, _ in AREAS if tag in used
    ]
    return document


def area_of(path: str) -> str:
    for tag, _, prefixes in AREAS:
        if path.startswith(prefixes):
            return tag
    # /api/messages/... is listed; anything else is a route nobody gave an area yet.
    raise ValueError(f"{path} has no area in web/api_docs.py AREAS")


def _examples(document: dict, operation: dict) -> None:
    body = operation.get("requestBody", {}).get("content", {}).get("application/json")
    if body is not None and "schema" in body:
        body["example"] = example(document, body["schema"])
    for status, response in operation.get("responses", {}).items():
        media = response.get("content", {}).get("application/json")
        if media is None or "schema" not in media:
            continue
        value = example(document, media["schema"])
        if str(status).startswith(("4", "5")) and isinstance(value, dict) and "error" in value:
            value["error"] = _error(status, response.get("description", ""), value["error"])
        media["example"] = value


def _error(status: str, description: str, detail: dict) -> dict:
    """An error example with the first code the response's description names."""
    codes = re.findall(r"`([a-z_]+)`", description)
    code = (
        codes[0]
        if codes
        else {"401": "unauthorized", "422": "invalid_request"}.get(str(status), "error")
    )
    sentence = re.sub(r"^`[a-z_]+`(?: \([^)]*\))?:\s*", "", description).split(".")[0].strip()
    return {"code": code, "message": (sentence[:1].upper() + sentence[1:]) or "What went wrong."}


def example(document: dict, schema: dict, name: str | None = None, depth: int = 0) -> Any:
    """A value that fits `schema`, chosen for a field called `name`."""
    schema = _resolve(document, schema)
    if depth > 8:
        return None
    if "example" in schema:
        return schema["example"]
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        preferred = _BY_NAME.get(name or "")
        return preferred if preferred in schema["enum"] else schema["enum"][0]
    for key in ("anyOf", "oneOf"):
        if key in schema:
            options = [_resolve(document, s) for s in schema[key]]
            useful = [s for s in options if s.get("type") != "null"] or options
            return example(document, useful[0], name, depth + 1)
    if "allOf" in schema:
        return example(document, schema["allOf"][0], name, depth + 1)
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((t for t in kind if t != "null"), "null")
    if kind == "object" or "properties" in schema:
        props = schema.get("properties", {})
        if props:
            return {key: example(document, value, key, depth + 1) for key, value in props.items()}
        extra = schema.get("additionalProperties")
        if isinstance(extra, dict) and extra:
            names = _resolve(document, schema.get("propertyNames", {})).get("enum", ["key"])
            return {key: example(document, extra, None, depth + 1) for key in names}
        return {}
    if kind == "array":
        item = example(document, schema.get("items", {}), _singular(name), depth + 1)
        return [item] * max(1, schema.get("minItems", 1))
    if kind == "integer":
        return _number(schema, _BY_NAME.get(name or ""), 42 if name and name.endswith("id") else 3)
    if kind == "number":
        return _number(schema, _BY_NAME.get(name or ""), 0.5)
    if kind == "boolean":
        return False
    if kind == "null":
        return None
    if kind == "string" or not kind:
        return _string(schema, name)
    return None


def _string(schema: dict, name: str | None) -> str:
    fmt = schema.get("format")
    if fmt == "date-time" or (name or "").endswith("_at"):
        return _TIME
    if fmt == "date":
        return _DATE
    value = _BY_NAME.get(name or "")
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        value = (name or "text").replace("_", " ")
    if "pattern" in schema and not re.search(schema["pattern"], value):
        value = "example"
    max_length = schema.get("maxLength")
    if max_length is not None:
        value = value[:max_length]
    min_length = schema.get("minLength", 0)
    return value.ljust(min_length, "x")


def _number(schema: dict, preferred: Any, fallback: float) -> float:
    value = preferred if isinstance(preferred, (int, float)) else fallback
    if "minimum" in schema:
        value = max(value, schema["minimum"])
    if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
        value = schema["exclusiveMinimum"] + 1
    if "maximum" in schema:
        value = min(value, schema["maximum"])
    if schema.get("type") == "integer":
        return int(value)
    return value


def _singular(name: str | None) -> str | None:
    if not name:
        return None
    return {"categories": "category", "replies": "reply"}.get(name, name.rstrip("s"))


def _resolve(document: dict, schema: dict) -> dict:
    while "$ref" in schema:
        _, *parts = schema["$ref"].split("/")
        target: Any = document
        for part in parts:
            target = target[part]
        schema = target
    return schema
