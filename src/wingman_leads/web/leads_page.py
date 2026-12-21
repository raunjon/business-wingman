"""The Leads page: every chat Wingman has, not only the ones waiting for the owner.

Each row opens the lead's conversation on the Desk. Needs a logged-in session.
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from wingman_leads.core.categories import NOT_SORTED, tags
from wingman_leads.core.priority import chat_priority
from wingman_leads.core.views import ChatSummary, all_chats
from wingman_leads.web.auth import require_login

router = APIRouter(dependencies=[Depends(require_login)])

_NOT_TEXT = "Photo, voice note or file"


@router.get("/leads")
def leads(request: Request) -> Response:
    deps = request.app.state.deps
    k = deps.holder.current
    now = deps.clock()
    with deps.session_factory() as session:
        chats = [
            {
                **_row(c, k.settings.zone),
                "priority": chat_priority(c, k=k, now=now),
                "categories": tags(k, c.categories),
                "not_sorted": NOT_SORTED if c.categories is None else None,
            }
            for c in all_chats(session)
        ]
    return request.app.state.templates.TemplateResponse(request, "leads.html", {"chats": chats})


def _row(chat: ChatSummary, zone) -> dict:
    lead, last = chat.lead, chat.last_message
    if last is None:
        preview, at = "", lead.created_at
    else:
        at = last.created_at
        text = (last.body or "").strip() if last.kind == "text" else _NOT_TEXT
        first_line = text.splitlines()[0] if text else ""
        preview = f"You: {first_line}" if last.direction == "out" else first_line
    if chat.waiting:
        status = ("waiting", "Waiting for you")
    elif chat.unanswered:
        status = ("unanswered", "Not answered yet")
    else:
        status = ("answered", "Answered")
    return {
        "lead_id": lead.id,
        "name": lead.display_name or lead.external_id,
        "channel": "WhatsApp" if lead.channel == "whatsapp_cloud" else lead.channel.capitalize(),
        "preview": preview,
        "at": at.astimezone(zone).strftime("%d %b, %H:%M"),
        "messages": chat.message_count,
        "status": status[0],
        "status_label": status[1],
    }
