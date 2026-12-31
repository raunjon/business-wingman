"""The built-in simulator: play a lead in the browser, with no WhatsApp number.

Messages typed here go through `MessagingCore.receive_inbound` on the `simulator` channel, the
same path a real channel's messages take, and the lead and its messages are marked
`source="simulator"`. Replies reach the page because the simulator channel is an ordinary
channel: whatever the core sends to it is stored and shown.

Only mounted when `SIMULATOR_ENABLED` is on; every route needs a logged-in session.
"""

import re
from datetime import datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from wingman_leads.core.views import ChatFilter, ChatSummary, all_chats, lead_view
from wingman_leads.core.worker import CLAIM_LEASE_SECONDS, CurrentDrafter, process_due
from wingman_leads.db.models import Lead
from wingman_leads.db.scope import for_workspace
from wingman_leads.web.dashboard import (
    AVATAR_COLOURS,
    PAGE_OF_MESSAGES,
    avatar_initials,
    chat_time,
    thread,
)
from wingman_leads.web.page_workspace import DASHBOARD, holder_of, workspace_of

router = APIRouter(prefix="/simulator", dependencies=DASHBOARD)

CHANNEL = "simulator"
SOURCE = "simulator"


def slug(name: str) -> str:
    """The lead's id on the simulator channel, from the name typed: "Asha Rao" → "asha-rao"."""
    # Cut before the final strip, so the id never ends in "-" and slug(slug(x)) == slug(x).
    return re.sub(r"[^a-z0-9]+", "-", name.lower())[:64].strip("-")


@router.get("")
def page(
    request: Request, lead: str | None = None, new: bool = False, messages: int = 0
) -> Response:
    """The simulator as a chat app seen from the lead's side: a list of simulator leads, and the
    picked lead's conversation with a composer. With no lead picked (or `new`), the chat pane
    asks for a new lead's name. A phone shows one pane at a time, as on the Desk."""
    deps = request.app.state.deps
    now = deps.clock()
    workspace_id = workspace_of(request)
    zone = holder_of(request).current.settings.zone
    with deps.session_factory() as session:
        picked = _lead(session, lead, workspace_id) if lead and not new else None
        chats = all_chats(session, filters=ChatFilter(channel=CHANNEL), workspace_id=workspace_id)
        rows = [_row(c, now, zone, picked) for c in chats if c.lead.source == SOURCE]
        context = {
            # A phone opens on the list once there is one to pick from.
            "mode": "lead" if picked or new or not rows else "list",
            "chats": rows,
            "picked": _picked(request, session, picked, messages) if picked else None,
        }
    return request.app.state.templates.TemplateResponse(request, "simulator.html", context)


@router.post("/send")
def send(
    request: Request,
    lead: Annotated[str, Form()] = "",
    lead_name: Annotated[str, Form()] = "",
    text: Annotated[str, Form()] = "",
    kind: Annotated[Literal["text", "other"], Form()] = "text",
) -> Response:
    """Deliver one message as the lead, through the messaging core.

    `lead` is an existing simulator lead's id (the page's form for a picked lead sends it), so
    its messages always reach that lead. Otherwise `lead_name` names a new or existing lead.
    """
    name = lead_name.strip()
    external_id = lead or slug(name)
    if not external_id:
        raise HTTPException(400, "Give the lead a name with at least one letter or digit.")
    if kind == "text" and not text.strip():
        raise HTTPException(400, "Type a message first.")

    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    with deps.session_factory() as session:
        if lead:
            _lead(session, lead, workspace_id)  # 404 for an id that isn't a simulator lead
        deps.core_for(workspace_id).receive_inbound(
            session,
            channel=CHANNEL,
            external_lead_id=external_id,
            external_message_id=f"simin-{uuid4().hex}",
            kind=kind,
            body=text.strip() if kind == "text" else None,
            received_at=deps.clock(),
            # A message to a picked lead leaves its name as it is.
            display_name=None if lead else name,
            source=SOURCE,
        )
        session.commit()
        if request.headers.get("HX-Request"):
            return _fragment(request, session, _lead(session, external_id, workspace_id))
    return RedirectResponse(f"/simulator?lead={quote(external_id)}", status_code=303)


@router.get("/{external_id}/messages")
def messages(request: Request, external_id: str, messages: int = 0) -> Response:
    """The conversation as the lead sees it; the page polls this so replies show up."""
    deps = request.app.state.deps
    with deps.session_factory() as session:
        return _fragment(
            request, session, _lead(session, external_id, workspace_of(request)), messages
        )


@router.post("/run-due")
def run_due(request: Request, lead: Annotated[str, Form()] = "") -> Response:
    """Skip the debounce for simulator leads, then run one worker pass now.

    Only leads no worker holds are pulled forward: changing the due time of a lead being
    drafted would make that draft look outdated. Real leads keep their own debounce.
    """
    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    k = holder_of(request).current
    now = deps.clock()
    with deps.session_factory() as session:
        lease_start = now - timedelta(seconds=CLAIM_LEASE_SECONDS)
        session.execute(
            for_workspace(update(Lead), Lead, workspace_id)
            .where(
                Lead.source == SOURCE,
                Lead.draft_due_at.is_not(None),
                Lead.draft_due_at > now,
                or_(Lead.draft_claimed_at.is_(None), Lead.draft_claimed_at <= lease_start),
            )
            .values(draft_due_at=now)
            .execution_options(synchronize_session=False)
        )
        session.commit()
        process_due(
            session,
            now=now,
            knowledge=k,
            drafter=CurrentDrafter(lambda: deps.drafter_for(workspace_id)),
            core=deps.core_for(workspace_id),
            notifier=deps.notifier_for(workspace_id),
            base_url=deps.settings.public_base_url,
            clock=deps.clock,
        )
    if request.headers.get("HX-Request"):
        return Response(status_code=204)
    target = f"/simulator?lead={quote(slug(lead))}" if slug(lead) else "/simulator"
    return RedirectResponse(target, status_code=303)


def _lead(session: Session, external_id: str, workspace_id: int) -> Lead:
    lead = session.scalar(
        for_workspace(select(Lead), Lead, workspace_id).where(
            Lead.channel == CHANNEL, Lead.external_id == external_id, Lead.source == SOURCE
        )
    )
    if lead is None:
        raise HTTPException(404, "No such simulator lead")
    return lead


def _row(chat: ChatSummary, now: datetime, zone: ZoneInfo, picked: Lead | None) -> dict:
    """One simulator lead in the list, with its last message as the lead sees it."""
    lead, last = chat.lead, chat.last_message
    if last is None:
        preview, at = "", lead.created_at
    else:
        at = last.created_at
        text = (last.body or "").strip() if last.kind == "text" else "Photo"
        preview = text.splitlines()[0] if text else ""
    return {
        "id": lead.external_id,
        "name": lead.display_name or lead.external_id,
        "initials": avatar_initials(lead.display_name or lead.external_id),
        "colour": lead.id % AVATAR_COLOURS,
        "preview": preview,
        "mine": last is not None and last.direction == "in",
        "when": chat_time(at, now, zone),
        "selected": picked is not None and picked.id == lead.id,
    }


def _picked(request: Request, session: Session, lead: Lead, show: int) -> dict:
    name = lead.display_name or lead.external_id
    return {
        "id": lead.external_id,
        "lead_id": lead.id,
        "name": name,
        "initials": avatar_initials(name),
        "colour": lead.id % AVATAR_COLOURS,
        "show": show,
        "thread": _thread(request, session, lead, show),
    }


def _thread(request: Request, session: Session, lead: Lead, show: int) -> list[dict]:
    deps = request.app.state.deps
    k = holder_of(request).current
    now = deps.clock()
    show = max(show, PAGE_OF_MESSAGES)
    view = lead_view(session, lead.id, now=now, limit=show, workspace_id=lead.workspace_id)
    here = f"/simulator?lead={quote(lead.external_id)}"
    return thread(view, now, k.settings.zone, show, here=here, lead_side=k.settings.name)


def _fragment(request: Request, session: Session, lead: Lead, show: int = 0) -> Response:
    return request.app.state.templates.TemplateResponse(
        request, "_sim_thread.html", {"thread": _thread(request, session, lead, show)}
    )
