"""Meta's WhatsApp webhook: `/webhooks/whatsapp`, the one public route besides login and health.

`GET` answers Meta's verification handshake. `POST` checks the body's HMAC-SHA256 signature
(`X-Hub-Signature-256`, keyed with WHATSAPP_APP_SECRET) before reading anything in it, then hands
each lead message to `MessagingCore.receive_inbound`, which drops repeats by message id, waits
out bursts and supersedes stale drafts. Any error while storing answers 500 so Meta retries;
a retry is safe because repeats are dropped. Without a connected number both answer 404; the
settings are read on each delivery (BW-120).

Template entries (`message_template_status_update`, `template_category_update`, BW-70) record
Meta's review of a submitted template (`setup_agent.submission.apply`), and the owner is told
when one is decided.

Status entries move an outbound message's delivery status forward (`core.delivery`). A reply that
failed puts the lead back in the owner's waiting list and sends an ntfy alert naming the lead.

A relay that forwards Meta's payloads unchanged and signs them with its own secret works the same
way: set that secret as WHATSAPP_APP_SECRET.

Nothing here logs message text, phone numbers, the body or a secret.
"""

import hashlib
import hmac
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse, Response
from starlette.concurrency import run_in_threadpool

from wingman_leads.core import lead_offerings
from wingman_leads.core.delivery import Failure, alert, handle_failure, record_status
from wingman_leads.settings import ResolvedSettings
from wingman_leads.setup_agent import submission
from wingman_leads.setup_agent.submission import TemplateUpdate

log = logging.getLogger(__name__)

router = APIRouter()

PATH = "/webhooks/whatsapp"
CHANNEL = "whatsapp_cloud"
# Meta's deliveries are a few kilobytes; anything near this is not from Meta.
MAX_BODY_BYTES = 1024 * 1024
_SIGNATURE = re.compile(r"sha256=([0-9a-fA-F]{64})")
_TYPE = re.compile(r"[a-z_]{1,32}")


@dataclass(frozen=True)
class _Inbound:
    external_lead_id: str
    external_message_id: str
    kind: Literal["text", "other"]
    body: str
    received_at: datetime
    display_name: str | None
    # The click-to-WhatsApp ad the lead came from (Meta's `referral.source_id`), if any.
    ad_id: str | None = None


@dataclass(frozen=True)
class _Status:
    external_message_id: str
    status: str
    at: datetime
    error_code: int | None
    error: str | None


@router.get(PATH)
def verify(
    request: Request,
    mode: Annotated[str | None, Query(alias="hub.mode")] = None,
    token: Annotated[str | None, Query(alias="hub.verify_token")] = None,
    challenge: Annotated[str | None, Query(alias="hub.challenge")] = None,
) -> Response:
    """Meta's handshake when the webhook URL is saved: echo the challenge if the token matches."""
    expected = _connected(request).whatsapp_verify_token.get_secret_value()
    if (
        mode == "subscribe"
        and token is not None
        and challenge is not None
        and hmac.compare_digest(token.encode(), expected.encode())
    ):
        return PlainTextResponse(challenge)
    log.warning("WhatsApp webhook verification refused")
    return PlainTextResponse("Forbidden", status_code=403)


@router.post(PATH)
async def receive(request: Request) -> Response:
    deps = request.app.state.deps
    ours = _connected(request)
    body = await _read_body(request)
    if body is None:
        log.warning("WhatsApp webhook refused: body over %d bytes", MAX_BODY_BYTES)
        return PlainTextResponse("Too large", status_code=413)

    secret = ours.whatsapp_app_secret.get_secret_value()
    if not _signed(body, request.headers.get("X-Hub-Signature-256"), secret):
        log.warning("WhatsApp webhook refused: missing or wrong signature")
        return PlainTextResponse("Forbidden", status_code=403)

    try:
        data = json.loads(body)
    except ValueError:
        # Signed, so it came from Meta (or the relay), but retrying won't fix it.
        log.warning("WhatsApp webhook: signed body is not JSON; ignored")
        return PlainTextResponse("Bad request", status_code=400)

    phone_number_id = ours.whatsapp_phone_number_id
    messages = _inbound_messages(data, phone_number_id, deps.clock)
    statuses = _statuses(data, phone_number_id, deps.clock)
    updates = _template_updates(data, ours.whatsapp_business_account_id)
    if updates:
        try:
            decisions = await run_in_threadpool(_apply_templates, deps, updates)
        except Exception as error:
            log.error(
                "WhatsApp webhook: template update failed (%s); Meta will retry",
                type(error).__name__,
            )
            return PlainTextResponse("Error", status_code=500)
        await run_in_threadpool(
            submission.tell, deps.notifier, deps.settings.public_base_url, decisions
        )
    if not messages and not statuses:
        return PlainTextResponse("OK")
    try:
        stored, failures = await run_in_threadpool(_store, deps, messages, statuses)
    except Exception as error:
        # Only the type: a database error's text can carry the message being stored.
        log.error("WhatsApp webhook: storing failed (%s); Meta will retry", type(error).__name__)
        return PlainTextResponse("Error", status_code=500)
    if messages:
        log.info(
            "WhatsApp webhook: %d new message(s), %d repeat(s)", stored, len(messages) - stored
        )
    if failures:
        log.warning("WhatsApp webhook: %d reply(ies) not delivered", len(failures))
        # After the commit, and never a reason to make Meta retry: the status is stored.
        await run_in_threadpool(alert, deps.notifier, deps.settings.public_base_url, failures)
    return PlainTextResponse("OK")


def _connected(request: Request) -> ResolvedSettings:
    """The settings the number is connected with now; 404 when it isn't, as if there were no
    such route."""
    ours = request.app.state.deps.resolved
    if not ours.whatsapp_configured:
        raise HTTPException(status_code=404)
    return ours


async def _read_body(request: Request) -> bytes | None:
    """The raw body, or None once it passes MAX_BODY_BYTES (without reading the rest)."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _signed(body: bytes, header: str | None, secret: str) -> bool:
    match = _SIGNATURE.fullmatch(header or "")
    if match is None:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, match.group(1).lower())


def _store(deps, messages: list[_Inbound], statuses: list[_Status]) -> tuple[int, list[Failure]]:
    """Store one delivery in one transaction: return how many messages were new, and the replies
    that this delivery made fail."""
    new = 0
    failures: list[Failure] = []
    with deps.session_factory() as session:
        for m in messages:
            result = deps.core.receive_inbound(
                session,
                channel=CHANNEL,
                external_lead_id=m.external_lead_id,
                external_message_id=m.external_message_id,
                kind=m.kind,
                body=m.body,
                received_at=m.received_at,
                display_name=m.display_name,
            )
            if not result.duplicate:
                lead_offerings.from_ad(
                    session, result.lead_id, m.ad_id, deps.holder.current, deps.clock()
                )
            new += not result.duplicate
        for st in statuses:
            failed = record_status(
                session,
                channel=CHANNEL,
                external_message_id=st.external_message_id,
                status=st.status,
                at=st.at,
                received_at=deps.clock(),
                error_code=st.error_code,
                error=st.error,
            )
            if failed is None:
                continue
            failure = handle_failure(
                session, failed, now=deps.clock(), knowledge_version=deps.holder.current.version
            )
            if failure is not None:
                failures.append(failure)
        session.commit()
    return new, failures


def _apply_templates(deps, updates: list[TemplateUpdate]) -> list[submission.Decision]:
    decisions = []
    with deps.session_factory() as session:
        for update in updates:
            try:
                decision = submission.apply(session, deps.holder, update, deps.clock())
            except Exception:
                # Those already applied won't be decisions on Meta's redelivery: tell them now.
                submission.tell(deps.notifier, deps.settings.public_base_url, decisions)
                raise
            if decision is not None:
                decisions.append(decision)
    return decisions


_TEMPLATE_FIELDS = ("message_template_status_update", "template_category_update")


def _template_updates(data: object, business_account_id: str | None) -> list[TemplateUpdate]:
    """Meta's news about templates on our business account: review decisions and new
    categories. Entries for another account are skipped."""
    if not isinstance(data, dict) or data.get("object") != "whatsapp_business_account":
        return []
    found: list[TemplateUpdate] = []
    for entry in _dicts(data.get("entry")):
        if business_account_id and str(entry.get("id")) != business_account_id:
            continue
        for change in _dicts(entry.get("changes")):
            value = change.get("value")
            if change.get("field") not in _TEMPLATE_FIELDS or not isinstance(value, dict):
                continue
            template_id = value.get("message_template_id")
            fields = {
                "meta_id": str(template_id) if template_id is not None else None,
                "name": _text(value.get("message_template_name")),
                "language": _text(value.get("message_template_language")),
            }
            if change["field"] == "template_category_update":
                category = _text(value.get("new_category"))
                if category and category.lower() in ("marketing", "utility", "authentication"):
                    found.append(TemplateUpdate(**fields, category=category.lower()))
                continue
            event = _text(value.get("event"))
            if event:
                update = TemplateUpdate.from_event(event, **fields, reason=_reason_text(value))
                if update is not None:
                    found.append(update)
    return found


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _reason_text(value: dict) -> str | None:
    """Meta's reason in words: `other_info` has a title and description for rejections and
    pauses; `reason` is a code such as INCORRECT_CATEGORY, or NONE."""
    info = value.get("other_info") if isinstance(value.get("other_info"), dict) else {}
    words = [w for w in (_text(info.get("title")), _text(info.get("description"))) if w]
    if words:
        return ": ".join(words)
    code = _text(value.get("reason"))
    if code and code.upper() != "NONE":
        return code.replace("_", " ").capitalize()
    return None


def _statuses(data: object, phone_number_id: str, clock) -> list[_Status]:
    """The delivery statuses in one delivery for our phone number, in the order Meta sent them."""
    found: list[_Status] = []
    for value in _values(data, phone_number_id):
        for report in _dicts(value.get("statuses")):
            message_id, status = report.get("id"), report.get("status")
            if not isinstance(message_id, str) or not message_id or not isinstance(status, str):
                continue
            error = next(iter(_dicts(report.get("errors"))), {})
            code = error.get("code")
            text = error.get("title") or error.get("message")
            found.append(
                _Status(
                    external_message_id=message_id,
                    status=status,
                    at=_received_at(report.get("timestamp"), clock),
                    error_code=code
                    if isinstance(code, int) and not isinstance(code, bool)
                    else None,
                    error=text if isinstance(text, str) else None,
                )
            )
    return found


def _values(data: object, phone_number_id: str) -> list[dict]:
    """The `value` of each `messages` change addressed to our phone number."""
    if not isinstance(data, dict) or data.get("object") != "whatsapp_business_account":
        return []
    return [
        change["value"]
        for entry in _dicts(data.get("entry"))
        for change in _dicts(entry.get("changes"))
        if change.get("field") == "messages"
        and isinstance(change.get("value"), dict)
        and isinstance(change["value"].get("metadata"), dict)
        and change["value"]["metadata"].get("phone_number_id") == phone_number_id
    ]


def _inbound_messages(data: object, phone_number_id: str, clock) -> list[_Inbound]:
    """The lead messages in one delivery for our phone number. Statuses (see `_statuses`) and
    other fields are skipped."""
    if not isinstance(data, dict) or data.get("object") != "whatsapp_business_account":
        return []
    found: list[_Inbound] = []
    for entry in _dicts(data.get("entry")):
        for change in _dicts(entry.get("changes")):
            if change.get("field") != "messages" or not isinstance(change.get("value"), dict):
                continue
            value = change["value"]
            metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
            if metadata.get("phone_number_id") != phone_number_id:
                if value.get("messages"):
                    log.info("WhatsApp webhook: ignored messages for another phone number")
                continue
            for error in _dicts(value.get("errors")):
                log.warning("WhatsApp webhook reported error code %s", error.get("code"))
            names = {
                contact.get("wa_id"): _profile_name(contact)
                for contact in _dicts(value.get("contacts"))
            }
            for message in _dicts(value.get("messages")):
                parsed = _parse(message, names, clock)
                if parsed is not None:
                    found.append(parsed)
    return found


def _parse(message: dict, names: dict, clock) -> _Inbound | None:
    sender, message_id = message.get("from"), message.get("id")
    if (
        not isinstance(sender, str)
        or not sender
        or not isinstance(message_id, str)
        or not message_id
    ):
        log.warning("WhatsApp webhook: skipped a message without a sender or id")
        return None
    kind, body = _content(message)
    return _Inbound(
        external_lead_id=sender,
        external_message_id=message_id,
        kind=kind,
        body=body,
        received_at=_received_at(message.get("timestamp"), clock),
        display_name=names.get(sender),
        ad_id=_ad_id(message),
    )


def _ad_id(message: dict) -> str | None:
    """The ad a click-to-WhatsApp message came from: Meta sends it on the lead's first message."""
    referral = message.get("referral")
    if not isinstance(referral, dict) or referral.get("source_type") != "ad":
        return None
    source = referral.get("source_id")
    return source if isinstance(source, str) and source else None


def _content(message: dict) -> tuple[Literal["text", "other"], str]:
    """Text a person typed or tapped; anything else is a labelled `other` for a person."""
    kind = message.get("type")
    if kind == "text":
        text = _field(message, "text", "body")
    elif kind == "interactive":
        interactive = message.get("interactive")
        reply_type = interactive.get("type") if isinstance(interactive, dict) else None
        text = (
            _field(interactive, reply_type, "title")
            if reply_type in ("button_reply", "list_reply")
            else None
        )
    elif kind == "button":  # a quick-reply button on a template
        text = _field(message, "button", "text")
    else:
        text = None
    if text is not None:
        return "text", text
    label = kind if isinstance(kind, str) and _TYPE.fullmatch(kind) else "message"
    return "other", f"[{label}]"


def _field(container: object, key: object, name: str) -> str | None:
    inner = container.get(key) if isinstance(container, dict) and isinstance(key, str) else None
    value = inner.get(name) if isinstance(inner, dict) else None
    return value if isinstance(value, str) and value.strip() else None


def _received_at(timestamp: object, clock) -> datetime:
    """Meta's own time (Unix seconds as a string); the arrival time if it is missing or odd."""
    try:
        return datetime.fromtimestamp(int(str(timestamp)), UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return clock()


def _profile_name(contact: dict) -> str | None:
    profile = contact.get("profile")
    name = profile.get("name") if isinstance(profile, dict) else None
    return name.strip() or None if isinstance(name, str) else None


def _dicts(value: object) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []
