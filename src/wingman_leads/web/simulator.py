"""The built-in simulator: play a lead in the browser, with no WhatsApp number.

Messages typed here go through `MessagingCore.receive_inbound` on the `simulator` channel, the
same path a real channel's messages take, and the lead and its messages are marked
`source="simulator"`. Replies reach the page because the simulator channel is an ordinary
channel: whatever the core sends to it is stored and shown.

Only mounted when `SIMULATOR_ENABLED` is on; every route needs a logged-in session.
"""

import re
from datetime import timedelta
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from wingman_leads.core.views import lead_view
from wingman_leads.core.worker import CLAIM_LEASE_SECONDS, process_due
from wingman_leads.db.models import Lead
from wingman_leads.web.auth import require_login

router = APIRouter(prefix="/simulator", dependencies=[Depends(require_login)])

CHANNEL = "simulator"
SOURCE = "simulator"
_NOT_TEXT = "(photo)"


def slug(name: str) -> str:
    """The lead's id on the simulator channel, from the name typed: "Asha Rao" → "asha-rao"."""
    # Cut before the final strip, so the id never ends in "-" and slug(slug(x)) == slug(x).
    return re.sub(r"[^a-z0-9]+", "-", name.lower())[:64].strip("-")


@router.get("")
def page(request: Request, lead: str | None = None) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        leads = session.scalars(
            select(Lead).where(Lead.source == SOURCE).order_by(Lead.last_inbound_at.desc())
        ).all()
        picked = _lead(session, lead) if lead else None
        context = {
            "leads": [
                {"id": x.external_id, "name": x.display_name or x.external_id} for x in leads
            ],
            "picked": picked.external_id if picked else None,
            "picked_name": (picked.display_name or picked.external_id) if picked else "",
            "messages": _messages(request, session, picked) if picked else [],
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
    with deps.session_factory() as session:
        if lead:
            _lead(session, lead)  # 404 for an id that isn't a simulator lead
        deps.core.receive_inbound(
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
            return _fragment(request, session, _lead(session, external_id))
    return RedirectResponse(f"/simulator?lead={quote(external_id)}", status_code=303)


@router.get("/{external_id}/messages")
def messages(request: Request, external_id: str) -> Response:
    """The conversation as the lead sees it; the page polls this so replies show up."""
    deps = request.app.state.deps
    with deps.session_factory() as session:
        return _fragment(request, session, _lead(session, external_id))


@router.post("/run-due")
def run_due(request: Request, lead: Annotated[str, Form()] = "") -> Response:
    """Skip the debounce for simulator leads, then run one worker pass now.

    Only leads no worker holds are pulled forward: changing the due time of a lead being
    drafted would make that draft look outdated. Real leads keep their own debounce.
    """
    deps = request.app.state.deps
    now = deps.clock()
    with deps.session_factory() as session:
        lease_start = now - timedelta(seconds=CLAIM_LEASE_SECONDS)
        session.execute(
            update(Lead)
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
            knowledge=deps.holder.current,
            drafter=deps.drafter,
            core=deps.core,
            notifier=deps.notifier,
            base_url=deps.settings.public_base_url,
            clock=deps.clock,
        )
    if request.headers.get("HX-Request"):
        return Response(status_code=204)
    target = f"/simulator?lead={quote(slug(lead))}" if slug(lead) else "/simulator"
    return RedirectResponse(target, status_code=303)


def _lead(session: Session, external_id: str) -> Lead:
    lead = session.scalar(
        select(Lead).where(
            Lead.channel == CHANNEL, Lead.external_id == external_id, Lead.source == SOURCE
        )
    )
    if lead is None:
        raise HTTPException(404, "No such simulator lead")
    return lead


def _messages(request: Request, session: Session, lead: Lead) -> list[dict]:
    deps = request.app.state.deps
    zone = deps.holder.current.settings.zone
    view = lead_view(session, lead.id, now=deps.clock())
    return [
        {
            # Seen from the lead's side: their own messages are "me", replies are the business.
            "mine": m.direction == "in",
            "body": m.body if m.kind == "text" else _NOT_TEXT,
            "at": m.created_at.astimezone(zone).strftime("%H:%M"),
        }
        for m in view.messages
    ]


def _fragment(request: Request, session: Session, lead: Lead) -> Response:
    return request.app.state.templates.TemplateResponse(
        request, "_sim_messages.html", {"messages": _messages(request, session, lead)}
    )
