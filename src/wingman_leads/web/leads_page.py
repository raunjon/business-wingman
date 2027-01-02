"""The Leads page: every chat Wingman has, not only the ones waiting for the owner.

Each row opens the lead's conversation on the Desk. Needs a logged-in session.
"""

from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import Response

from wingman_leads.core import lead_offerings, priority, stages
from wingman_leads.core.categories import NOT_SORTED, OTHER_LABEL, tags
from wingman_leads.core.priority import chat_priority
from wingman_leads.core.views import PER_PAGE, ChatFilter, ChatSummary, all_chats, count_chats
from wingman_leads.knowledge.check import RESERVED_CATEGORY
from wingman_leads.knowledge.models import Knowledge
from wingman_leads.web.page_workspace import DASHBOARD, holder_of, workspace_of

router = APIRouter(dependencies=DASHBOARD)

_NOT_TEXT = "Photo, voice note or file"
# How each channel is named to the owner; `relay` leads come through the business's own system.
_CHANNELS = {"whatsapp_cloud": "WhatsApp", "relay": "Your system"}

STATUSES = {
    "open": "Open",
    "waiting": "Waiting for you",
    "unanswered": "Not answered yet",
    "answered": "Answered",
}
PRIORITIES = {"high": "High priority", "normal": "Normal priority", "low": "Low priority"}
INTEREST = {"warm": "Warm", "cool": "Cool", "cold": "Cold"}
NEW = {"today": "New today"}
# The order filters are shown and kept in links.
FILTERS = (
    "call",
    "stage",
    "interest",
    "offering",
    "status",
    "priority",
    "category",
    "channel",
    "new",
    "q",
)
# Leads at a stage a person does (a call): the call list (BW-78).
CALL = {"1": "To call"}


@router.get("/leads")
def leads(request: Request) -> Response:
    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    k = holder_of(request).current
    now = deps.clock()
    channels = sorted(deps.core_for(workspace_id).channels)
    chosen = _chosen(request.query_params, k, channels)
    filters = ChatFilter(
        status=chosen["status"],
        priority=chosen["priority"],
        category=chosen["category"],
        channel=chosen["channel"],
        q=chosen["q"],
        created_since=start_of_day(now, k.settings.zone) if chosen["new"] else None,
        interest=chosen["interest"],
        offering=lead_offerings.choice(k, chosen["offering"]) if chosen["offering"] else None,
        stages=stages.stage_filter(k.path, chosen["stage"], bool(chosen["call"])),
        open_only=bool(chosen["call"]),
    )
    rules = priority.rules(k, now)
    page = _page(request.query_params.get("page"))
    with deps.session_factory() as session:
        total = count_chats(session, filters=filters, rules=rules, workspace_id=workspace_id)
        last_page = max(1, -(-total // PER_PAGE))
        page = min(page, last_page)
        # Whom to deal with first (BW-77): warm, then cool, then cold; the latest writer first.
        found = all_chats(
            session,
            filters=filters,
            rules=rules,
            page=page,
            order="interest",
            workspace_id=workspace_id,
        )
        links = lead_offerings.current_many(session, [c.lead.id for c in found], k, workspace_id)
        chats = [chat_row(c, k, now, links[c.lead.id]) for c in found]
    labels = {
        "call": CALL,
        "stage": _stages(k),
        "interest": INTEREST,
        "offering": _offerings(k),
        "status": STATUSES,
        "priority": PRIORITIES,
        "category": _categories(k),
        "channel": {c: _channel_label(c) for c in channels},
        "new": NEW,
    }
    context = {
        "chats": chats,
        "total": total,
        "chosen": chosen,
        "options": {
            name: labels[name]
            for name in (
                "stage",
                "interest",
                "offering",
                "status",
                "priority",
                "category",
                "channel",
            )
            if labels[name]
        },
        "active": [
            {
                "label": f"“{value}”" if name == "q" else labels[name][value],
                "remove": _url(chosen, without=name),
            }
            for name, value in chosen.items()
            if value
        ],
        # The filters chosen in the box: the call list is a view of its own, not one of them, so
        # on a phone it doesn't open the box over the list (BW-80).
        "filtered": [name for name, value in chosen.items() if value and name != "call"],
        "clear_url": "/leads",
        "call_url": _url({**chosen, "call": "1"}) if _human(k) else None,
        "calling": bool(chosen["call"]),
        "prev_url": _url(chosen, page=page - 1) if page > 1 else None,
        "next_url": _url(chosen, page=page + 1) if page < last_page else None,
        "page": page,
        "last_page": last_page,
    }
    return request.app.state.templates.TemplateResponse(request, "leads.html", context)


def chat_row(
    chat: ChatSummary, k: Knowledge, now: datetime, link: lead_offerings.Link | None = None
) -> dict:
    """One chat as a Leads page row (also used on the Overview page). `link` is the lead's
    offering; one that only defaults to the current offering isn't shown."""
    shown = link if link is not None and link.how != "current" else None
    return {
        **_row(chat, k.settings.zone),
        "offering": shown.offering.name if shown else None,
        "offering_suggested": bool(shown and shown.suggested),
        "interest": _interest(chat.lead),
        "stage": stages.stage_view(k.path, chat.lead),
        "priority": chat_priority(chat, k=k, now=now),
        "categories": tags(k, chat.categories),
        "not_sorted": NOT_SORTED if chat.categories is None else None,
    }


def start_of_day(now: datetime, zone: ZoneInfo) -> datetime:
    """Midnight today in the business's time zone."""
    return now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)


def _chosen(params, k: Knowledge, channels: list[str]) -> dict[str, str | None]:
    """The filters in the query string. A value the page doesn't know is ignored."""
    known = {
        "call": CALL,
        "stage": _stages(k),
        "interest": INTEREST,
        "offering": _offerings(k),
        "status": STATUSES,
        "priority": PRIORITIES,
        "category": _categories(k),
        "channel": channels,
        "new": NEW,
    }
    chosen: dict[str, str | None] = {}
    for name, values in known.items():
        value = params.get(name)
        chosen[name] = value if value in values else None
    q = (params.get("q") or "").strip()
    chosen["q"] = q[:200] or None
    return chosen


def _human(k: Knowledge) -> list[str]:
    return stages.human(k.path)


def _stages(k: Knowledge) -> dict[str, str]:
    """The path's stages by name, in order."""
    return {s.id: s.name for s in k.path.stages} if k.path else {}


def _offerings(k: Knowledge) -> dict[str, str]:
    """The knowledge's offerings by name: current ones first, then upcoming, then past."""
    rank = {"current": 0, "upcoming": 1, "past": 2}
    return {o.id: o.name for o in sorted(k.offerings, key=lambda o: rank[o.status])}


def _interest(lead) -> dict | None:
    """How interested the lead looks and the first reason, or None before it is worked out."""
    if not lead.interest:
        return None
    reasons = lead.interest_reasons or []
    return {
        "level": lead.interest,
        "label": INTEREST.get(lead.interest, lead.interest.capitalize()),
        "reason": reasons[0] if reasons else None,
    }


def _categories(k: Knowledge) -> dict[str, str]:
    """The business's categories by name, then the drafter's own "other"."""
    return {**{c.id: c.label for c in k.categories}, RESERVED_CATEGORY: OTHER_LABEL}


def _page(value: str | None) -> int:
    try:
        return max(1, int(value or 1))
    except ValueError:
        return 1


def _url(chosen: dict[str, str | None], *, without: str | None = None, page: int = 1) -> str:
    """The Leads page with these filters (less `without`), at `page`."""
    params = [(n, chosen[n]) for n in FILTERS if chosen.get(n) and n != without]
    if page > 1:
        params.append(("page", str(page)))
    return "/leads" + (f"?{urlencode(params)}" if params else "")


def _channel_label(channel: str) -> str:
    return _CHANNELS.get(channel, channel.capitalize())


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
        "channel": _channel_label(lead.channel),
        "preview": preview,
        "at": at.astimezone(zone).strftime("%d %b, %H:%M"),
        "messages": chat.message_count,
        "status": status[0],
        "status_label": status[1],
    }
