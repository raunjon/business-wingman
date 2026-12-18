"""Dashboard pages: the approval queue and one lead's page with its reply composer.

Every route here needs a logged-in session. Actions answer with a redirect (post/redirect/get),
so a phone's back button or a reload never repeats a send. When an action is refused, the
redirect goes to the lead's page with an `error` code that the page turns into plain words.
"""

from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.assistant.models import model_label
from wingman_leads.core import actions
from wingman_leads.core.messaging import WindowClosed
from wingman_leads.core.views import lead_view, pending_queue
from wingman_leads.db.models import Draft, Lead
from wingman_leads.knowledge.models import Faq, Knowledge, Offering, Section
from wingman_leads.web.auth import require_login

router = APIRouter(dependencies=[Depends(require_login)])

# Why an action was refused, keyed by the `error` code in the redirect. Unknown codes show nothing.
ERRORS = {
    "superseded": (
        "Not sent: the lead wrote again after this draft was made. A new draft that answers "
        "all their messages will appear in the queue shortly."
    ),
    "already_decided": (
        "Nothing was sent: this draft was already dealt with (sent, replied to or marked handled)."
    ),
    "window_closed": (
        "Not sent: the 24-hour reply window has closed (the lead's last message is more than a "
        "day old). Only an approved template can reach them now."
    ),
    "empty": "Nothing was sent: the reply is empty. Write something first.",
}

_NOT_TEXT = "(not text: a photo, voice note or file)"

# Check failures that only route a draft to a person; the rest mean the draft may state
# something wrong, so they are shown as alerts.
ROUTING_CODES = {"unknown_category", "sensitive_category"}


@router.get("/")
def queue(request: Request) -> Response:
    deps = request.app.state.deps
    now = deps.clock()
    k = deps.holder.current
    with deps.session_factory() as session:
        cards = [_card(d, k, now) for d in pending_queue(session)]
    return request.app.state.templates.TemplateResponse(request, "queue.html", {"cards": cards})


@router.get("/leads/{lead_id}")
def lead_page(request: Request, lead_id: int, error: str | None = None) -> Response:
    return _render_lead(request, lead_id, error)


def _render_lead(
    request: Request,
    lead_id: int,
    error: str | None,
    *,
    composer_text: str | None = None,
    status_code: int = 200,
) -> Response:
    """The lead page. `composer_text` puts the owner's own words back in the box after a
    refused send, so nothing they typed is lost."""
    deps = request.app.state.deps
    now = deps.clock()
    k = deps.holder.current
    zone = k.settings.zone
    with deps.session_factory() as session:
        try:
            view = lead_view(session, lead_id, now=now)
        except LookupError:
            raise HTTPException(404, "No such lead") from None
        draft = view.pending_draft
        context = {
            "lead_id": view.lead.id,
            "name": _name(view.lead),
            "messages": [
                {
                    "direction": m.direction,
                    "who": _who(m.sender),
                    "body": m.body if m.kind == "text" else _NOT_TEXT,
                    "at": m.created_at.astimezone(zone).strftime("%d %b, %H:%M"),
                }
                for m in view.messages
            ],
            "draft": _card(draft, k, now) if draft else None,
            "window_open": view.window_open,
            "error": ERRORS.get(error or ""),
            "composer_text": composer_text,
        }
    return request.app.state.templates.TemplateResponse(
        request, "lead.html", context, status_code=status_code
    )


@router.post("/drafts/{draft_id}/send")
def send_draft(
    request: Request, draft_id: int, final_text: Annotated[str | None, Form()] = None
) -> Response:
    """Send what the composer holds (`final_text`): unchanged counts as sent as drafted.

    A blank box is refused rather than falling back to the draft: the owner cleared it, so
    sending the original would not be what they meant. Without `final_text` at all, the draft
    goes as drafted.
    """
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead_id = session.scalar(select(Draft.lead_id).where(Draft.id == draft_id))
        if lead_id is None:
            raise HTTPException(404, "No such draft")
        if final_text is not None:
            # Browsers send a textarea's line breaks as CRLF; an untouched draft must still
            # compare equal to what was drafted.
            final_text = final_text.replace("\r\n", "\n")
            if not final_text.strip():
                return _refused(lead_id, "empty")
        try:
            actions.approve(
                session, draft_id, core=deps.core, now=deps.clock(), final_text=final_text
            )
        except actions.DraftNotPending as refused:
            code = _not_pending_code(refused.status)
            if code == "superseded" and final_text is not None:
                # The lead wrote again: show the new message with the owner's words kept.
                return _render_lead(
                    request, lead_id, code, composer_text=final_text, status_code=409
                )
            return _refused(lead_id, code)
        except WindowClosed:
            return _refused(lead_id, "window_closed")
        except ValueError:
            return _refused(lead_id, "empty")
    return RedirectResponse("/", status_code=303)


@router.post("/leads/{lead_id}/reply")
def reply(request: Request, lead_id: int, text: Annotated[str, Form()] = "") -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        _require_lead(session, lead_id)
        text = text.replace("\r\n", "\n")
        if not text.strip():
            return _refused(lead_id, "empty")
        try:
            actions.reply_myself(session, lead_id, text.strip(), core=deps.core, now=deps.clock())
        except WindowClosed:
            return _refused(lead_id, "window_closed")
    return RedirectResponse("/", status_code=303)


@router.post("/leads/{lead_id}/handled")
def handled(request: Request, lead_id: int) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        _require_lead(session, lead_id)
        actions.handled_outside(session, lead_id, now=deps.clock())
    return RedirectResponse("/", status_code=303)


def _require_lead(session: Session, lead_id: int) -> None:
    if session.get(Lead, lead_id) is None:
        raise HTTPException(404, "No such lead")


def _refused(lead_id: int, code: str) -> Response:
    return RedirectResponse(f"/leads/{lead_id}?error={code}", status_code=303)


def _not_pending_code(status: str) -> str:
    if status == "superseded":
        return "superseded"
    if status == "expired":
        return "window_closed"
    return "already_decided"


def _card(draft: Draft, k: Knowledge, now: datetime) -> dict:
    """What the queue and the lead page show about one pending draft."""
    return {
        "id": draft.id,
        "lead_id": draft.lead_id,
        "name": _name(draft.lead),
        "waiting": _waiting(now - draft.created_at),
        "categories": draft.categories,
        "reply": draft.reply,
        "needs_human_reason": draft.needs_human_reason,
        "error": draft.error,
        **_notes_and_alerts(draft),
        "citations": [_citation(c, k) for c in draft.citations],
        # "none" marks a draft held for a person without calling a model (a photo, say).
        "model": None if draft.model == "none" else draft.model,
        "model_label": model_label(draft.model),
    }


def _notes_and_alerts(draft: Draft) -> dict[str, list[str]]:
    """Why a draft needs the owner, split by severity: `alerts` could make the reply wrong,
    `notes` only explain why a person decides. Each check detail is already a plain sentence."""
    alerts: list[str] = []
    notes: list[str] = [draft.needs_human_reason] if draft.needs_human_reason else []
    if draft.error:
        alerts.append(f"The assistant couldn't write a reply ({draft.error}).")
    for f in draft.check_failures:
        text = f.get("detail") or f.get("code", "")
        (notes if f.get("code") in ROUTING_CODES else alerts).append(text)
    return {"alerts": alerts, "notes": notes}


def _name(lead: Lead) -> str:
    return lead.display_name or lead.external_id


def _who(sender: str) -> str:
    names = {"lead": "Lead", "assistant": "Assistant", "owner": "You", "api": "API"}
    return names.get(sender, sender)


def _citation(entry_id: str, k: Knowledge) -> str:
    """The cited entry's own name, so the owner can recognise it."""
    entry = k.entry(entry_id)
    if isinstance(entry, Offering):
        return entry.name
    if isinstance(entry, Faq):
        return entry.question
    if isinstance(entry, Section):
        return entry.title
    return f"{entry_id} (not in the knowledge files)"


def _waiting(age: timedelta) -> str:
    minutes = max(0, int(age.total_seconds() // 60))
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    return f"{hours // 24} d {hours % 24} h"
