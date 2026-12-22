"""Reading the WhatsApp Business Account's message templates from Meta's Graph API (BW-65).

`GET /<business-account-id>/message_templates`, a page of 100 at a time, following
`paging.next`. Only reads, so it needs the token and the business account id but not the phone
number or the webhook: a business whose own system receives and delivers its messages (the relay
channel) can still let Wingman read its templates.

The token is only ever put in the Authorization header, and only sent to graph.facebook.com: a
`next` link pointing anywhere else is not followed. A template Wingman can't make sense of (an
unknown category, no body) is skipped and named, not fatal: the rest are still read.
"""

import logging
from dataclasses import dataclass, field

import httpx
from pydantic import ValidationError

from wingman_leads.channels.whatsapp_cloud import GRAPH_URL, TIMEOUT, _reason
from wingman_leads.knowledge.models import PLACEHOLDER, Template

log = logging.getLogger(__name__)

PAGE_SIZE = 100
# Meta allows a few hundred templates per account; this stops a paging loop, not a real account.
MAX_PAGES = 50
_FIELDS = "id,name,language,status,category,components,parameter_format"

FETCH_FAILURES = {
    "token": (
        "WhatsApp refused Wingman's access token (invalid, expired or missing the "
        "whatsapp_business_management permission). Set a new WHATSAPP_ACCESS_TOKEN and restart "
        "Wingman."
    ),
    "refused": (
        "WhatsApp refused to list the templates. Check that WHATSAPP_BUSINESS_ACCOUNT_ID is the "
        "WhatsApp Business Account's id (WhatsApp > API Setup in the Meta app) and that the "
        "token's system user has access to it. The error code is in the server log."
    ),
    "rate_limited": "WhatsApp is limiting calls from this app. Wait a minute and try again.",
    "blocked": (
        "WhatsApp has restricted this account (an account or policy block). Check it in Meta's "
        "WhatsApp Manager."
    ),
    "unreachable": (
        "WhatsApp couldn't be reached or had a problem of its own. Try again in a minute."
    ),
}

# Meta's statuses, folded into Wingman's: anything that can't be sent and won't come back by
# itself is "disabled". A status Meta adds later is "disabled" too, until Wingman knows it.
_STATUSES = {
    "APPROVED": "approved",
    "PENDING": "pending",
    "IN_APPEAL": "pending",
    "REJECTED": "rejected",
    "PAUSED": "paused",
    "DISABLED": "disabled",
    "PENDING_DELETION": "disabled",
    "DELETED": "disabled",
    "ARCHIVED": "disabled",
    "LIMIT_EXCEEDED": "disabled",
}


class TemplateSubmitError(Exception):
    """Meta didn't take a template (BW-70). The message is Meta's own words for the owner
    (`error_user_title` and `error_user_msg`, which name what to fix) when it gives them, or one
    of `FETCH_FAILURES`; never the token."""


@dataclass(frozen=True)
class Submitted:
    meta_id: str
    # Wingman's status and category, as Meta answered (a new template is pending).
    status: str
    category: str | None


class TemplatesFetchError(Exception):
    """Meta didn't list the templates. `reason` is a key of `FETCH_FAILURES`; the message is that
    sentence, never a token or Meta's own error text."""

    def __init__(self, reason: str):
        if reason not in FETCH_FAILURES:
            raise ValueError(f"unknown fetch failure '{reason}'")
        self.reason = reason
        super().__init__(FETCH_FAILURES[reason])


@dataclass(frozen=True)
class FetchedTemplates:
    templates: list[Template]
    # "name (language)" of each template on the account that Wingman couldn't read.
    skipped: list[str] = field(default_factory=list)
    # False when reading stopped before the last page (the page limit, or a next link Wingman
    # won't follow): templates not in the list may still be on the account.
    complete: bool = True


class MetaTemplates:
    def __init__(
        self,
        token: str,
        business_account_id: str,
        *,
        version: str,
        client: httpx.Client,
    ):
        self._headers = {"Authorization": f"Bearer {token}"}
        self._base = f"{GRAPH_URL}/{version}"
        self._url = f"{self._base}/{business_account_id}/message_templates"
        self._client = client

    def create(self, payload: dict) -> Submitted:
        """Create a template on the account (`drafts.meta_payload`); Meta reviews it."""
        body = self._post(self._url, payload)
        meta_id = body.get("id")
        if not isinstance(meta_id, (str, int)) or isinstance(meta_id, bool) or not str(meta_id):
            raise _submit_failed("unreachable", "no template id in the answer")
        category = body.get("category")
        return Submitted(
            str(meta_id),
            _status(body.get("status") or "PENDING"),
            str(category).lower() if category else None,
        )

    def update(self, meta_id: str, payload: dict) -> Submitted:
        """Edit a rejected (or paused) template in place and send it for review again. Meta
        keeps its name and language; the category and components are replaced."""
        if not meta_id.isdigit():
            raise ValueError("a Meta template id is digits")
        self._post(
            f"{self._base}/{meta_id}",
            {"category": payload["category"], "components": payload["components"]},
        )
        return Submitted(meta_id, "pending", None)

    def _post(self, url: str, payload: dict) -> dict:
        try:
            response = self._client.post(url, json=payload, headers=self._headers, timeout=TIMEOUT)
        except httpx.HTTPError as error:
            raise _submit_failed("unreachable", type(error).__name__) from None
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.is_success and isinstance(body, dict):
            return body
        error = body.get("error") if isinstance(body, dict) else None
        error = error if isinstance(error, dict) else {}
        detail = (
            f"HTTP {response.status_code}, code {error.get('code')}, subcode "
            f"{error.get('error_subcode')}, fbtrace_id {error.get('fbtrace_id')}"
        )
        title, message = error.get("error_user_title"), error.get("error_user_msg")
        if isinstance(message, str) and message.strip():
            log.warning("WhatsApp refused a template: %s", detail)
            words = message.strip()
            if isinstance(title, str) and title.strip():
                words = f"{title.strip()}: {words}"
            raise TemplateSubmitError(words)
        reason = _reason(response.status_code, error.get("code"))
        raise _submit_failed(reason if reason in FETCH_FAILURES else "refused", detail)

    def fetch(self) -> FetchedTemplates:
        templates: list[Template] = []
        skipped: list[str] = []
        url: str | None = self._url
        params: dict | None = {"fields": _FIELDS, "limit": PAGE_SIZE}
        complete = False
        for _ in range(MAX_PAGES):
            body = self._get(url, params)
            for data in body["data"]:
                try:
                    templates.append(template_from_graph(data))
                except (ValueError, ValidationError, TypeError, KeyError):
                    name = _label(data)
                    log.warning("Skipped WhatsApp template %s: Wingman couldn't read it", name)
                    skipped.append(name)
            link = _next_link(body)
            if link is None:
                complete = True
                break
            if not link.startswith(f"{GRAPH_URL}/"):
                # The token goes with every request: never to anywhere but the Graph API.
                log.warning("Ignored a templates page link that doesn't point at the Graph API")
                break
            # The next link carries every parameter, cursor included.
            url, params = link, None
        else:
            log.warning("Stopped reading templates after %s pages", MAX_PAGES)
        return FetchedTemplates(templates, skipped, complete=complete)

    def _get(self, url: str, params: dict | None) -> dict:
        try:
            response = self._client.get(url, params=params, headers=self._headers, timeout=TIMEOUT)
        except httpx.HTTPError as error:
            raise _fetch_failed("unreachable", type(error).__name__) from None
        try:
            body = response.json()
        except ValueError:
            body = None

        if response.is_success:
            if not isinstance(body, dict) or not isinstance(body.get("data"), list):
                raise _fetch_failed("unreachable", f"HTTP {response.status_code}, no template list")
            return body

        error = body.get("error") if isinstance(body, dict) else None
        error = error if isinstance(error, dict) else {}
        code = error.get("code")
        reason = _reason(response.status_code, code)
        raise _fetch_failed(
            reason if reason in FETCH_FAILURES else "refused",
            f"HTTP {response.status_code}, code {code}, subcode {error.get('error_subcode')}, "
            f"fbtrace_id {error.get('fbtrace_id')}",
        )


def template_from_graph(data: dict) -> Template:
    """One template as Meta describes it, as Wingman keeps it in templates.yaml. Raises
    ValueError (or a pydantic ValidationError) for one it can't read."""
    header_format: str | None = None
    header = body = footer = ""
    buttons: list[dict] = []
    variables: list[dict] = []
    has_body = False
    for component in data.get("components") or []:
        kind = str(component.get("type", "")).upper()
        example = component.get("example") or {}
        if kind == "HEADER":
            header_format = str(component.get("format", "TEXT")).lower()
            if header_format == "text":
                header = component.get("text") or ""
                variables += _variables(
                    "header",
                    header,
                    (example.get("header_text") or []),
                    example.get("header_text_named_params"),
                )
        elif kind == "BODY":
            has_body = True
            body = component.get("text") or ""
            positional = example.get("body_text") or [[]]
            variables += _variables(
                "body", body, positional[0], example.get("body_text_named_params")
            )
        elif kind == "FOOTER":
            footer = component.get("text") or ""
        elif kind == "BUTTONS":
            for position, button in enumerate(component.get("buttons") or [], start=1):
                kept = {"type": str(button.get("type", "")).lower(), "text": button.get("text", "")}
                if button.get("url"):
                    kept["url"] = button["url"]
                    examples = button.get("example") or []
                    variables += _variables(
                        f"button {position}",
                        button["url"],
                        [_url_value(button["url"], examples[0])] if examples else [],
                        None,
                    )
                if button.get("phone_number"):
                    kept["phone_number"] = button["phone_number"]
                buttons.append(kept)
    if not has_body:
        raise ValueError("no body")

    return Template.model_validate(
        {
            "name": data["name"],
            "language": data["language"],
            "status": _status(data.get("status")),
            "category": str(data.get("category", "")).lower(),
            "meta_id": str(data["id"]) if data.get("id") is not None else None,
            "header_format": header_format,
            "header": header,
            "body": body,
            "footer": footer,
            "buttons": buttons,
            "variables": variables,
        }
    )


def _variables(part: str, text: str, positional: list, named: list | None) -> list[dict]:
    examples = {str(p.get("param_name")): str(p.get("example", "")) for p in (named or []) if p}
    found: list[dict] = []
    for key in PLACEHOLDER.findall(text):
        if any(v["key"] == key for v in found):
            continue
        example = examples.get(key, "")
        if not example and key.isdigit() and 0 < int(key) <= len(positional):
            example = str(positional[int(key) - 1])
        found.append({"part": part, "key": key, "example": example})
    return found


def _url_value(url: str, example: object) -> str:
    """Meta's example for a URL button is the whole URL; the variable is what follows the fixed
    part (https://site/t/{{1}} with https://site/t/T-4821 is T-4821)."""
    example = str(example)
    prefix = url.split("{{", 1)[0]
    return example[len(prefix) :] if prefix and example.startswith(prefix) else example


def _status(value: object) -> str:
    status = _STATUSES.get(str(value).upper())
    if status is None:
        log.warning("Unknown WhatsApp template status %r, treated as disabled", value)
        return "disabled"
    return status


def _label(data: object) -> str:
    if isinstance(data, dict):
        return f"{data.get('name', '?')} ({data.get('language', '?')})"
    return "?"


def _next_link(body: dict) -> str | None:
    paging = body.get("paging")
    link = paging.get("next") if isinstance(paging, dict) else None
    return link if isinstance(link, str) and link else None


def _fetch_failed(reason: str, detail: str) -> TemplatesFetchError:
    log.warning("Reading WhatsApp templates failed (%s): %s", reason, detail)
    return TemplatesFetchError(reason)


def _submit_failed(reason: str, detail: str) -> TemplateSubmitError:
    log.warning("Submitting a WhatsApp template failed (%s): %s", reason, detail)
    sentence = FETCH_FAILURES[reason]
    if reason == "refused":
        sentence = (
            "WhatsApp refused the template without saying why. Check it in Meta's WhatsApp "
            "Manager; the error code is in the server log."
        )
    return TemplateSubmitError(sentence)
