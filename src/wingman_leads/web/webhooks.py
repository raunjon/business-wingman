"""Meta's WhatsApp webhook: `/webhooks/whatsapp`, the one public route besides login and health.

`GET` answers Meta's verification handshake. `POST` checks the body's HMAC-SHA256 signature
(`X-Hub-Signature-256`, keyed with WHATSAPP_APP_SECRET) before reading anything in it, then hands
each lead message to `MessagingCore.receive_inbound`, which drops repeats by message id, waits
out bursts and supersedes stale drafts. Any error while storing answers 500 so Meta retries;
a retry is safe because repeats are dropped.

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

from fastapi import APIRouter, Query, Request
from fastapi.responses import PlainTextResponse, Response
from starlette.concurrency import run_in_threadpool

from wingman_leads.channels.whatsapp_cloud import delivery_failure
from wingman_leads.core.delivery import needs_answer_again, record_status
from wingman_leads.core.worker import NOTIFY_TITLE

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


@dataclass(frozen=True)
class _Status:
    external_message_id: str
    status: str
    at: datetime
    error_code: int | None
    error: str | None


@dataclass(frozen=True)
class _Failure:
    """A reply that just failed, for the owner's alert once the delivery is stored."""

    lead_id: int
    lead_name: str


@router.get(PATH)
def verify(
    request: Request,
    mode: Annotated[str | None, Query(alias="hub.mode")] = None,
    token: Annotated[str | None, Query(alias="hub.verify_token")] = None,
    challenge: Annotated[str | None, Query(alias="hub.challenge")] = None,
) -> Response:
    """Meta's handshake when the webhook URL is saved: echo the challenge if the token matches."""
    expected = request.app.state.deps.settings.whatsapp_verify_token.get_secret_value()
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
    body = await _read_body(request)
    if body is None:
        log.warning("WhatsApp webhook refused: body over %d bytes", MAX_BODY_BYTES)
        return PlainTextResponse("Too large", status_code=413)

    secret = deps.settings.whatsapp_app_secret.get_secret_value()
    if not _signed(body, request.headers.get("X-Hub-Signature-256"), secret):
        log.warning("WhatsApp webhook refused: missing or wrong signature")
        return PlainTextResponse("Forbidden", status_code=403)

    try:
        data = json.loads(body)
    except ValueError:
        # Signed, so it came from Meta (or the relay), but retrying won't fix it.
        log.warning("WhatsApp webhook: signed body is not JSON; ignored")
        return PlainTextResponse("Bad request", status_code=400)

    phone_number_id = deps.settings.whatsapp_phone_number_id
    messages = _inbound_messages(data, phone_number_id, deps.clock)
    statuses = _statuses(data, phone_number_id, deps.clock)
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
        await run_in_threadpool(_alert, deps, failures)
    return PlainTextResponse("OK")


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


def _store(deps, messages: list[_Inbound], statuses: list[_Status]) -> tuple[int, list[_Failure]]:
    """Store one delivery in one transaction: return how many messages were new, and the replies
    that this delivery made fail."""
    new = 0
    failures: list[_Failure] = []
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
            new += not result.duplicate
        for st in statuses:
            failed = record_status(
                session,
                channel=CHANNEL,
                external_message_id=st.external_message_id,
                status=st.status,
                at=st.at,
                error_code=st.error_code,
                error=st.error,
            )
            if failed is None:
                continue
            needs_answer_again(
                session,
                failed,
                delivery_failure(st.error_code),
                now=deps.clock(),
                knowledge_version=deps.holder.current.version,
            )
            failures.append(_Failure(failed.lead_id, failed.lead.display_name or "a lead"))
        session.commit()
    return new, failures


def _alert(deps, failures: list[_Failure]) -> None:
    base = deps.settings.public_base_url.rstrip("/")
    for failure in failures:
        try:
            deps.notifier.notify(
                NOTIFY_TITLE,
                f"Your reply to {failure.lead_name} wasn't delivered; it needs answering again.",
                f"{base}/leads/{failure.lead_id}",
            )
        except Exception as error:
            log.warning("WhatsApp webhook: alert not sent (%s)", type(error).__name__)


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
    )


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
