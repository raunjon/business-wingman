"""Sending templates from the Desk (BW-81): a stage's proposal, sent as is or with the owner's
values, or dismissed; and any approved template, sent by hand. Only to leads on Wingman's own
number: a relay lead's system sends its templates. Needs a logged-in session."""

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from wingman_leads.channels.base import ChannelError
from wingman_leads.core import lead_offerings, template_sends
from wingman_leads.db.models import Lead, TemplateSend
from wingman_leads.db.scope import get_in_workspace
from wingman_leads.web.page_workspace import DASHBOARD, holder_of, workspace_of

router = APIRouter(dependencies=DASHBOARD)

VALUE_PREFIX = "v:"


@router.get("/leads/{lead_id}/templates")
def send_page(request: Request, lead_id: int, template: str | None = None) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead = _lead(session, lead_id, workspace_of(request))
        return _render(request, session, lead, template, None)


@router.post("/leads/{lead_id}/templates")
async def send_by_hand(request: Request, lead_id: int) -> Response:
    form = await request.form()
    # The send waits on WhatsApp (up to its timeout) and the lead's lock: off the event loop,
    # so other requests (webhooks, live updates) aren't held up.
    return await run_in_threadpool(
        _send_by_hand, request, lead_id, str(form.get("template", "")), _values(form)
    )


def _send_by_hand(request: Request, lead_id: int, name: str, given: dict[str, str]) -> Response:
    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    k = holder_of(request).current
    core = deps.core_for(workspace_id)
    with deps.session_factory() as session:
        lead = _lead(session, lead_id, workspace_of(request))
        template = template_sends.pick(k, name)
        if template is None:
            raise HTTPException(422, "No such approved template")
        values = template_sends.clean(template, given)
        try:
            lead = template_sends.lock_lead(session, lead_id, workspace_id)
            message_id = template_sends.send(
                session, core, lead, template, values, sender="owner", now=deps.clock()
            )
            template_sends.retire(session, lead.id, template.name, deps.clock(), workspace_id)
            session.add(
                TemplateSend(
                    workspace_id=workspace_id,
                    lead_id=lead.id,
                    template=template.name,
                    language=template.language,
                    source="desk",
                    status="sent",
                    proposed=values,
                    values=values,
                    message_id=message_id,
                    created_at=deps.clock(),
                    decided_at=deps.clock(),
                    decided_by="desk",
                )
            )
            session.commit()
        except (template_sends.CantSend, ChannelError) as error:
            session.rollback()
            return _render(request, session, lead, name, str(error), values, status_code=400)
    return RedirectResponse(f"/leads/{lead_id}", status_code=303)


@router.post("/leads/{lead_id}/templates/{send_id}")
async def decide_proposal(request: Request, lead_id: int, send_id: int) -> Response:
    form = await request.form()
    action = str(form.get("action", ""))
    if action not in ("send", "dismiss"):
        raise HTTPException(422, "Send or dismiss")
    return await run_in_threadpool(_decide, request, lead_id, send_id, action, _values(form))


def _decide(
    request: Request, lead_id: int, send_id: int, action: str, given: dict[str, str]
) -> Response:
    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    k, core = holder_of(request).current, deps.core_for(workspace_id)
    with deps.session_factory() as session:
        try:
            acted = template_sends.act_on_proposal(
                session,
                core,
                k,
                lead_id,
                send_id,
                action,
                given,
                by="desk",
                now=deps.clock(),
                workspace_id=workspace_id,
            )
        except (template_sends.CantSend, ChannelError):
            # The proposal keeps the values tried and why it failed; the Desk shows both.
            return RedirectResponse(f"/leads/{lead_id}#stage-proposal", status_code=303)
        if acted is None:
            raise HTTPException(404, "No such proposal")
    return RedirectResponse(f"/leads/{lead_id}", status_code=303)


def _lead(session: Session, lead_id: int, workspace_id: int) -> Lead:
    lead = get_in_workspace(session, Lead, lead_id, workspace_id)
    if lead is None:
        raise HTTPException(404, "No such lead")
    return lead


def _values(form) -> dict[str, str]:
    return {
        k.removeprefix(VALUE_PREFIX): str(v) for k, v in form.items() if k.startswith(VALUE_PREFIX)
    }


def _render(
    request: Request,
    session: Session,
    lead: Lead,
    name: str | None,
    error: str | None,
    values: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    k = holder_of(request).current
    if lead.channel in template_sends.NOT_SENDING:
        raise HTTPException(
            409, "This lead writes through your own system, which sends its templates."
        )
    templates = template_sends.approved(k)
    chosen = template_sends.pick(k, name) if name else None
    context = {
        "lead": {"id": lead.id, "name": lead.display_name or lead.external_id},
        "templates": [t.name for t in templates],
        "chosen": chosen,
        "error": error,
    }
    if chosen is not None:
        if values is None:
            link = lead_offerings.current(session, lead.id, k, lead.workspace_id)
            values = template_sends.fill(chosen, lead, link.offering if link else None, k)
        context["fields"] = template_sends.fields(chosen, values)
        context["text"] = template_sends.render(chosen, values)
        context["header_note"] = template_sends.header_note(chosen)
    return request.app.state.templates.TemplateResponse(
        request, "send_template.html", context, status_code=status_code
    )
