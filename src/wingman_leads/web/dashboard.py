"""Dashboard pages: the Desk, with the list of every chat (those waiting for the owner first), one
lead's conversation and reply box, and the chat info panel behind the header's ⓘ button: the lead,
the knowledge the pending draft used, what the chat is about and its past drafts.

Every route here needs a logged-in session. Actions answer with a redirect (post/redirect/get),
so a phone's back button or a reload never repeats a send. When an action is refused, the
redirect goes to the lead's page with an `error` code that the page turns into plain words.
"""

import math
import uuid
import zlib
from datetime import datetime, timedelta
from typing import Annotated
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from wingman_leads.assistant.claude import BUDGET_REACHED
from wingman_leads.assistant.models import model_label
from wingman_leads.channels.base import SEND_FAILURES, ChannelError
from wingman_leads.channels.whatsapp_cloud import delivery_failure
from wingman_leads.checks.run import FactMark, check_reply, mark_facts
from wingman_leads.core import (
    actions,
    conversions,
    lead_facts,
    lead_offerings,
    redraft,
    signals,
    stages,
    template_sends,
)
from wingman_leads.core.categories import OTHER_LABEL
from wingman_leads.core.live import Cursor, cursor, delivered, mark_seen, messages_after
from wingman_leads.core.messaging import REPLY_WINDOW, MessagingCore, WindowClosed
from wingman_leads.core.priority import ROUTING_CODES, Priority, chat_priority
from wingman_leads.core.views import ChatFilter, ChatSummary, LeadView, all_chats, lead_view
from wingman_leads.db.models import Draft, Lead, LeadEvent, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace
from wingman_leads.knowledge.check import RESERVED_CATEGORY
from wingman_leads.knowledge.models import BUILTIN_SIGNALS, Faq, Knowledge, Offering, Section
from wingman_leads.web.page_workspace import (
    DASHBOARD,
    chosen,
    every,
    holder_of,
    page_path,
    workspace_of,
)

router = APIRouter(dependencies=DASHBOARD)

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
    # A channel (WhatsApp) refused or failed the send: `send_<reason>`.
    **{f"send_{reason}": sentence for reason, sentence in SEND_FAILURES.items()},
}

_NOT_TEXT_SHORT = "Photo, voice note or file"
_MEDIA = "📎 Photo, voice note or file. Open WhatsApp to see it."
# The simulator's only non-text message is a photo.
_PHOTO = "📷 Photo"
_CHANNELS = {"simulator": "Simulator", "whatsapp_cloud": "WhatsApp"}
# The header turns amber when the reply window has this little left.
_CLOSING_SOON = timedelta(hours=2)

# A long chat opens with this many of its newest messages; "Show earlier messages" adds as many.
PAGE_OF_MESSAGES = 100

# How many avatar colours app.css defines (.avatar-0 to .avatar-6); a lead keeps its colour by id.
AVATAR_COLOURS = 7

# The cookie that keeps the info panel open between chats on laptops (desk.js sets it).
INFO_COOKIE = "chat_info"

# What became of a draft, newest first in the info panel's "Past drafts".
_OUTCOMES = {
    "sent": "Sent as drafted",
    "sent_edited": "Edited, then sent",
    "auto_sent": "Sent by Wingman",
    "replied_by_owner": "You replied yourself",
    "handled_outside": "Handled outside the chat",
    "superseded": "Replaced: the lead wrote again",
    "expired": "Expired: the reply window closed",
}
# How many past drafts the panel lists.
PAST_DRAFTS = 10

_SOURCES = {"live": "Live", "simulator": "Simulator", "import": "Import"}

# What the reply card can be asked to do with Wingman's draft (`?draft=` on the lead page).
# "edit" moves it into the composer; "dismiss" hides it so the owner writes their own reply.
# The draft stays pending either way, until a reply goes out or the chat is marked handled.
DRAFT_VIEWS = ("card", "edit", "dismiss")

# Fact kinds in the card's "don't match" line: (one, many).
_KIND_WORDS = {
    "price": ("price", "prices"),
    "date": ("date", "dates"),
    "time": ("time", "times"),
    "link": ("link", "links"),
    "phone": ("phone number", "phone numbers"),
}
_COUNT_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five"}

# Quiet ticks on the owner's side of the conversation: label for screen readers and hover.
_DELIVERY = {"sent": "Sent", "delivered": "Delivered", "read": "Read", "failed": "Not delivered"}


@router.get("/")
def queue(request: Request, q: str | None = None) -> Response:
    """The chat list, with the most urgent waiting lead open beside it on wide screens. `q`
    narrows the list to chats whose name, number or messages contain it (BW-45's search)."""
    return _desk(request, None, mode="list", open_first=True, q=(q or "").strip() or None)


@router.get("/leads/{lead_id}")
def lead_page(
    request: Request,
    lead_id: int,
    error: str | None = None,
    messages: int = PAGE_OF_MESSAGES,
    draft: str = "card",
) -> Response:
    """One lead's chat. `messages` is how many of the newest to show ("Show earlier messages");
    `draft` is how Wingman's draft shows: as the reply card, in the composer to edit, or
    dismissed (BW-51). Plain links, so the card works without JavaScript. Opening it marks
    the chat read."""
    with request.app.state.deps.session_factory() as session:
        mark_seen(session, lead_id, workspace_of(request))
        session.commit()
    view = draft if draft in DRAFT_VIEWS else "card"
    return _desk(request, lead_id, mode="lead", error=error, show=messages, draft_view=view)


def _desk(
    request: Request,
    selected_id: int | None,
    *,
    mode: str,
    error: str | None = None,
    composer_text: str | None = None,
    without_buttons: bool = False,
    status_code: int = 200,
    open_first: bool = False,
    q: str | None = None,
    show: int = 0,
    draft_view: str = "card",
) -> Response:
    """The Desk: the chat list, one lead's conversation with its reply box, and the knowledge
    its draft used. `mode` says which pane a phone shows ("list" or "lead"). `composer_text`
    puts the owner's own words back in the box after a refused send, and `without_buttons`
    their "Send without buttons" tick (BW-94); `draft_view` says which
    box: "edit" for an edit of Wingman's draft, "card" for the owner's own reply. With
    `open_first`, the first waiting chat in the list is opened (on wide screens; a phone shows
    the list)."""
    deps = request.app.state.deps
    now = deps.clock()
    workspace_id = workspace_of(request)
    k = holder_of(request).current
    with deps.session_factory() as session:
        live_from = cursor(session, workspace_id)
        context, selected_id = _chat_list(
            session, k, now, selected_id, q, open_first, workspace_id=workspace_id
        )
        lead = None
        if selected_id is not None:
            try:
                show = max(show, PAGE_OF_MESSAGES)
                view = lead_view(
                    session, selected_id, now=now, limit=show, workspace_id=workspace_id
                )
            except LookupError:
                raise HTTPException(404, "No such lead") from None
            lead = _lead(session, view, k, now, show, draft_view)
            lead["composer_text"] = composer_text
            lead["without_buttons"] = without_buttons
        context |= {
            "mode": mode,
            "lead": lead,
            "error": ERRORS.get(error or ""),
            "info_open": _info_open(request, lead is not None),
            "live_url": _live_url(live_from, lead, q=q),
        }
    return request.app.state.templates.TemplateResponse(
        request, "desk.html", context, status_code=status_code
    )


def _chat_list(
    session: Session,
    k: Knowledge,
    now: datetime,
    selected_id: int | None,
    q: str | None,
    open_first: bool = False,
    *,
    workspace_id: int,
) -> tuple[dict, int | None]:
    """The chat list's part of the page, and which chat is open (the first waiting one, with
    `open_first`)."""
    zone = k.settings.zone
    chats = all_chats(session, filters=ChatFilter(q=q) if q else None, workspace_id=workspace_id)
    # Waiting chats by priority (BW-42): high is direction C's "Urgent" group. Within a
    # group, the lead who has waited longest first; everyone else newest activity first.
    waiting = sorted(
        ((c, chat_priority(c, k=k, now=now)) for c in chats if c.waiting),
        key=lambda pair: (pair[0].waiting_since or pair[0].lead.created_at, pair[0].lead.id),
    )
    urgent = [(c, p) for c, p in waiting if p.level == "high"]
    waiting = [(c, p) for c, p in waiting if p.level != "high"]
    recent = [c for c in chats if not c.waiting]
    if open_first and (urgent or waiting):
        selected_id = (urgent or waiting)[0][0].lead.id
    context = {
        "has_chats": bool(chats) or q is not None,
        "q": q,
        "no_match": q is not None and not chats,
        "urgent_chats": [_chat_row(c, now, zone, selected_id, p) for c, p in urgent],
        "waiting_chats": [_chat_row(c, now, zone, selected_id, p) for c, p in waiting],
        "recent_chats": [_chat_row(c, now, zone, selected_id) for c in recent],
    }
    return context, selected_id


def _info_open(request: Request, chat_open: bool) -> bool:
    """Laptops keep the info panel open between chats until it is closed; phones ignore this."""
    return chat_open and request.cookies.get(INFO_COOKIE) == "open"


def _lead(
    session: Session, view: LeadView, k: Knowledge, now: datetime, show: int, draft_view: str
) -> dict:
    """The open chat: header, conversation, the reply card and box, and the info panel."""
    return {
        **_head(view.lead, view.pending_draft, k, now),
        **_reply_parts(session, view, k, now, draft_view),
        "thread": thread(view, now, k.settings.zone, show),
        "window_open": view.window_open,
        # The range of messages on the page, for redrawing their ticks.
        "first_message_id": view.messages[0].id if view.messages else 0,
        "last_message_id": view.messages[-1].id if view.messages else 0,
        "read": _read(view.lead, view.messages[-1].id if view.messages else 0),
        "composer_text": None,
        "without_buttons": False,
    }


def _reply_parts(
    session: Session, view: LeadView, k: Knowledge, now: datetime, draft_view: str
) -> dict:
    """What changes with the pending draft: its card (`draft_view` says how it shows, BW-51),
    the knowledge it used, and the info panel."""
    draft = view.pending_draft
    card = _card(draft, k, now) if draft else None
    if card:
        card["quote"] = _quote(view, draft)
        if not draft.reply:
            draft_view = "none"
    else:
        draft_view = "none"
    workspace_id = view.lead.workspace_id
    [chat] = all_chats(session, lead_ids=[view.lead.id], workspace_id=workspace_id)
    return {
        "draft": card,
        "draft_view": draft_view,
        "facts": [_fact(c, k) for c in draft.citations] if draft else [],
        "interest": _interest(view.lead),
        "signals": [
            _signal(sig, k) for sig in signals.current(session, view.lead.id, workspace_id)
        ],
        "events": _lead_events(session, view.lead, now, k.settings.zone),
        "info": _info(view, chat, k, now, k.settings.zone),
        "offering": _offering(lead_offerings.current(session, view.lead.id, k, workspace_id), k),
        "stage": _stage(session, view.lead, k),
        "can_send_template": _can_send_template(view.lead, k),
        "conversion": _conversion(session, view.lead, k, now),
    }


def _read(lead: Lead, newest: int) -> bool:
    """Whether the owner has seen this chat up to its newest message."""
    return (lead.owner_seen_up_to_message_id or 0) >= newest


def _head(lead: Lead, draft: Draft | None, k: Knowledge, now: datetime) -> dict:
    return {
        "lead_id": lead.id,
        "name": _name(lead),
        "initials": avatar_initials(lead.display_name or lead.external_id),
        "colour": lead.id % AVATAR_COLOURS,
        "contact": _contact(lead),
        "window": _window(lead, now),
        # When free text stops being possible, for the poller (it can pass with no new data).
        "closes": _closes(lead, now),
        "draft": _card(draft, k, now) if draft else None,
        "warn": _warning_mark(draft),
    }


def _warning_mark(draft: Draft | None) -> int:
    """A short mark of the shown draft's send warning (0 for none), so the poller can tell when
    it changes on the same draft."""
    if draft is None or not draft.send_error:
        return 0
    return zlib.crc32(draft.send_error.encode()) or 1


def _closes(lead: Lead, now: datetime) -> int | None:
    """When the reply window closes, in whole seconds since the epoch; None when it's shut."""
    if lead.last_inbound_at is None or now - lead.last_inbound_at > REPLY_WINDOW:
        return None
    return math.ceil((lead.last_inbound_at + REPLY_WINDOW).timestamp())


def _live_url(at: Cursor, lead: dict | None, *, q: str | None, desk: bool = True) -> str:
    """Where the page's poller asks next: the cursor it has seen and, for an open chat, its
    newest message and the draft and window its reply box was made for."""
    params: dict[str, str | int] = {"c": at.encode()}
    if desk:
        params["list"] = 1
        if q:
            params["q"] = q
    if at.workspace_id != DEFAULT_WORKSPACE_ID:
        # Whose page it is (BW-126), to tell when the dashboard shows another's.
        params["ws"] = at.workspace_id
    if lead is not None:
        params |= {
            "lead": lead["lead_id"],
            # The bubble before the first shown: `from` is exclusive like `after`.
            "from": max(lead["first_message_id"] - 1, 0),
            "after": lead["last_message_id"],
            "read": int(lead["read"]),
            "draft": lead["draft"]["id"] if lead["draft"] else "none",
            "w": int(lead["window_open"]),
            "warn": lead["warn"],
        }
        if lead["closes"] is not None:
            params["closes"] = lead["closes"]
    return f"/live?{urlencode(params)}"


def default_live_url(request: Request) -> str:
    """The poller for a page other than the Desk: it keeps the nav's count and the title."""
    with request.app.state.deps.session_factory() as session:
        return _live_url(cursor(session, workspace_of(request)), None, q=None, desk=False)


@router.get("/live")
def live(
    request: Request,
    c: str | None = None,
    lead: int | None = None,
    first: Annotated[int, Query(alias="from")] = 0,
    after: int = 0,
    read: int = 1,
    draft: str = "none",
    w: int = 1,
    closes: int | None = None,
    warn: int = 0,
    typed: int = 0,
    viewing: int = 0,
    list: int = 0,  # noqa: A002 - the query parameter's name
    q: str | None = None,
    ws: int = DEFAULT_WORKSPACE_ID,
) -> Response:
    """What changed since the page's cursor `c`: 204 when nothing did (one query). Otherwise a
    new poller and the changed parts: the chat list (`list`), the open chat's (`lead`) messages
    after `after`, delivery ticks that moved, and its reply box, but only when the owner hasn't
    typed in it (`typed`). Then a notice says what changed and their words stay. While the chat
    is on screen (`viewing`), what arrives counts as read. A page of another workspace (`ws`)
    than the one the dashboard shows now is told so, and nothing of it is touched (BW-126)."""
    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    if ws != workspace_id:
        return _elsewhere(request, ws)
    seen = Cursor.decode(c)
    with deps.session_factory() as session:
        now_at = cursor(session, workspace_id)
        now = deps.clock()
        # The reply window closes by the clock alone, with nothing written to the database.
        window_passed = closes is not None and now.timestamp() >= closes
        # A chat on screen that the owner hasn't seen yet gets marked read, even when nothing
        # else changed (`/` opens the first waiting chat without marking it).
        to_mark = lead is not None and bool(viewing) and not read
        if seen == now_at and not window_passed and not to_mark:
            return Response(status_code=204)
        q = (q or "").strip() or None
        row = get_in_workspace(session, Lead, lead, workspace_id) if lead is not None else None
        if row is not None and viewing:
            mark_seen(session, row.id, workspace_id)
            session.commit()
            now_at = cursor(session, workspace_id)
        context: dict = {
            "waiting": session.scalar(
                for_workspace(select(func.count()), Draft, workspace_id)
                .select_from(Draft)
                .where(Draft.status == "pending")
            ),
            "list": bool(list),
            "lead": None,
            "info_open": _info_open(request, row is not None),
        }
        # Only the Desk needs the knowledge: any other page keeps up without it.
        k = holder_of(request).current if list or row is not None else None
        if list:
            context |= _chat_list(
                session, k, now, row.id if row else None, q, workspace_id=workspace_id
            )[0]
        live_lead = None
        if row is not None:
            context |= _live_chat(
                session,
                row,
                k,
                now,
                seen,
                now_at,
                first,
                after,
                draft,
                w,
                warn,
                typed,
                bool(viewing),
            )
            live_lead = context["live_lead"]
        context["live_url"] = _live_url(now_at, live_lead, q=q, desk=bool(list))
    return request.app.state.templates.TemplateResponse(request, "live_update.html", context)


def _elsewhere(request: Request, page_id: int) -> Response:
    """The notice for a page of workspace `page_id` when the dashboard shows another. Its poller
    keeps asking for the same page, for everything (`c` blank) once it is that workspace's turn
    again; without `closes` and with `read`, which would have it ask over and over meanwhile."""
    params = {k: v for k, v in request.query_params.items() if k not in _NOT_ASKED_AGAIN}
    context = {
        "live_url": f"/live?{urlencode({**params, 'c': '', 'read': 1})}",
        "page": next((w for w in every(request) if w.id == page_id), None),
        "now": chosen(request),
        "next": page_path(request),
    }
    return request.app.state.templates.TemplateResponse(request, "live_elsewhere.html", context)


# The poller adds the last two to each ask itself.
_NOT_ASKED_AGAIN = frozenset({"c", "read", "closes", "typed", "viewing"})


def _live_chat(
    session: Session,
    lead: Lead,
    k: Knowledge,
    now: datetime,
    seen: Cursor | None,
    now_at: Cursor,
    first: int,
    after: int,
    shown_draft: str,
    shown_window: int,
    shown_warning: int,
    typed: int,
    viewing: bool,
) -> dict:
    """The open chat's part of a live update."""
    zone = k.settings.zone
    workspace_id = lead.workspace_id
    pending = session.scalar(
        for_workspace(select(Draft), Draft, workspace_id)
        .where(Draft.lead_id == lead.id, Draft.status == "pending")
        .order_by(Draft.id.desc())
        .limit(1)
    )
    window_open = MessagingCore.window_open(lead, now)
    new = messages_after(session, lead.id, after, workspace_id)
    previous = get_in_workspace(session, Message, after, workspace_id) if after else None
    # The deliveries tally says that a tick moved, not which: redraw those the page shows.
    moved = seen is None or seen.deliveries != now_at.deliveries
    ticks = delivered(session, lead.id, first + 1, after, workspace_id) if moved else []
    current = str(pending.id) if pending else "none"
    reply_changed = current != shown_draft or int(window_open) != shown_window
    out = {
        **_head(lead, pending, k, now),
        "window_open": window_open,
        "composer_text": None,
        "without_buttons": False,
        "first_message_id": first + 1,
        "last_message_id": new[-1].id if new else after,
        # Marked just now when on screen; otherwise as stored (loaded before any marking).
        "read": viewing or _read(lead, new[-1].id if new else after),
    }
    notice = notice_link = None
    if reply_changed:
        # Shown instead of the new box when the owner is typing: known here (`typed`), or
        # found by the page when this answer lands (the box carries it as data-notice).
        notice, notice_link = _notice(lead, current, shown_draft, window_open)
        out |= {"notice": notice, "notice_link": notice_link}
    if reply_changed and not typed:
        # A new card (shown as a card, whatever the page's `?draft=` asked of the old one).
        view = lead_view(
            session, lead.id, now=now, limit=PAGE_OF_MESSAGES, workspace_id=workspace_id
        )
        out |= _reply_parts(session, view, k, now, "card")
    # The poller stays on what the reply box was made for until the box itself is replaced.
    live_lead = dict(out)
    if reply_changed and typed:
        live_lead["draft"] = {"id": shown_draft} if shown_draft != "none" else None
        live_lead["window_open"] = bool(shown_window)
        live_lead["warn"] = shown_warning
    # Same draft, new warning (a delivery failure noted on it): only the warning changes.
    warning_changed = not reply_changed and out["warn"] != shown_warning
    # A lead moved or a suggestion confirmed, maybe in another tab (BW-74).
    offering_changed = seen is None or seen.offerings != now_at.offerings
    if offering_changed and "offering" not in out:
        out["offering"] = _offering(lead_offerings.current(session, lead.id, k, workspace_id), k)
    # Rescored after a draft, by the hourly sweep or after a rules edit (BW-76).
    interest_changed = seen is None or seen.interest != now_at.interest
    out["interest"] = _interest(lead)
    # Moved along the path, or an event recorded, by the worker or in another tab (BW-78).
    path_changed = seen is None or seen.path != now_at.path
    # A delivery tick or a new message can change which facts the lead has seen (BW-79), and
    # another offering has other facts.
    path_changed = path_changed or moved or bool(new) or offering_changed
    # A proposal made, sent, dismissed or failed (BW-81), by the worker or in another tab.
    path_changed = path_changed or seen is None or seen.template_sends != now_at.template_sends
    if path_changed:
        out["stage"] = _stage(session, lead, k)
        out["can_send_template"] = _can_send_template(lead, k)
        out["conversion"] = _conversion(session, lead, k, now)
        out["events"] = _lead_events(session, lead, now, zone)
    return {
        "lead": out,
        "live_lead": live_lead,
        "appended": _appended(new, previous, lead, now, zone),
        "ticks": [_bubble(m, lead, zone) for m in ticks],
        "replace_reply": reply_changed and not typed,
        "warning_changed": warning_changed,
        "offering_changed": offering_changed,
        "interest_changed": interest_changed,
        "path_changed": path_changed,
        "notice": notice,
        "notice_link": notice_link,
    }


def _notice(
    lead: Lead, current: str, shown_draft: str, window_open: bool
) -> tuple[str, str | None]:
    """What a live update tells an owner who is typing, instead of touching their words."""
    if not window_open:
        return (
            "The 24-hour reply window has closed, so this reply can't be sent. "
            "Your text is kept so you can copy it.",
            None,
        )
    if current != "none":
        return "A new suggested reply is ready. Your text is kept.", f"/leads/{lead.id}"
    if shown_draft != "none":
        return (
            f"{_name(lead)} wrote again, so the suggested reply you're editing is out of date. "
            "Your text is kept; Wingman is writing a new suggestion.",
            None,
        )
    return "The chat changed. Your text is kept.", None


def _appended(
    messages: list[Message], previous: Message | None, lead: Lead, now: datetime, zone: ZoneInfo
) -> list[dict]:
    """New messages as they join the end of the conversation: a day separator when the day
    changes, bubbles grouped by side (the page moves the tail off the bubble before them)."""
    items: list[dict] = []
    day = previous.created_at.astimezone(zone).date() if previous else None
    for m in messages:
        local_day = m.created_at.astimezone(zone).date()
        if local_day != day:
            day = local_day
            items.append({"type": "day", "label": day_label(m.created_at, now, zone)})
        items.append(_bubble(m, lead, zone))
    _tails(items)
    return items


@router.post("/drafts/{draft_id}/send")
def send_draft(
    request: Request,
    draft_id: int,
    final_text: Annotated[str | None, Form()] = None,
    without_buttons: Annotated[bool, Form()] = False,
) -> Response:
    """Send what the composer holds (`final_text`): unchanged counts as sent as drafted. The
    draft's tap buttons (BW-94) go with it unless the owner ticked "Send without buttons".

    A blank box is refused rather than falling back to the draft: the owner cleared it, so
    sending the original would not be what they meant. Without `final_text` at all, the draft
    goes as drafted.
    """
    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    with deps.session_factory() as session:
        lead_id = session.scalar(
            for_workspace(select(Draft.lead_id), Draft, workspace_id).where(Draft.id == draft_id)
        )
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
                session,
                draft_id,
                core=deps.core_for(workspace_id),
                now=deps.clock(),
                final_text=final_text,
                decided_by="desk",
                without_buttons=without_buttons,
            )
        except actions.DraftNotPending as refused:
            code = _not_pending_code(refused.status)
            if code == "superseded" and final_text is not None:
                # The lead wrote again: show the new message with the owner's words kept.
                return _desk(
                    request,
                    lead_id,
                    mode="lead",
                    error=code,
                    composer_text=final_text,
                    status_code=409,
                    draft_view="edit",
                )
            return _refused(lead_id, code)
        except WindowClosed:
            return _refused(lead_id, "window_closed")
        except ChannelError as failed:
            # The draft stays pending; the page comes back with what the owner meant to send,
            # in the composer: their edit, or the draft itself when they sent it as drafted.
            if final_text is None:
                final_text = session.scalar(
                    for_workspace(select(Draft.reply), Draft, workspace_id).where(
                        Draft.id == draft_id
                    )
                )
            return _send_failed(
                request,
                lead_id,
                failed,
                final_text,
                draft_view="edit",
                without_buttons=without_buttons,
            )
        except ValueError:
            return _refused(lead_id, "empty")
    return _sent(lead_id)


@router.post("/leads/{lead_id}/reply")
def reply(request: Request, lead_id: int, text: Annotated[str, Form()] = "") -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        _require_lead(session, lead_id, workspace_of(request))
        text = text.replace("\r\n", "\n")
        if not text.strip():
            return _refused(lead_id, "empty")
        try:
            actions.reply_myself(
                session,
                lead_id,
                text.strip(),
                core=deps.core_for(workspace_of(request)),
                now=deps.clock(),
                decided_by="desk",
            )
        except WindowClosed:
            return _refused(lead_id, "window_closed")
        except ChannelError as failed:
            # Still the owner's own reply: the box must not turn into an edit of the draft.
            return _send_failed(request, lead_id, failed, text, draft_view="card")
    return _sent(lead_id)


@router.post("/leads/{lead_id}/offering")
def choose_offering(
    request: Request, lead_id: int, offering_id: Annotated[str, Form()] = ""
) -> Response:
    """The owner says which offering this lead is about (or confirms Wingman's suggestion)."""
    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    k = holder_of(request).current
    with deps.session_factory() as session:
        _require_lead(session, lead_id, workspace_of(request))
        try:
            lead_offerings.choose(session, lead_id, offering_id, k, deps.clock(), workspace_id)
        except ValueError:
            raise HTTPException(422, "No such offering") from None
        session.commit()
    return RedirectResponse(f"/leads/{lead_id}", status_code=303)


@router.post("/leads/{lead_id}/events")
def record_event(request: Request, lead_id: int, event: Annotated[str, Form()] = "") -> Response:
    """Mark paid / Cancelled, for a business with no system to send them (BW-78): stored as the
    API stores a lead event, so the lead moves along the path the same way, and a draft waiting
    without it is drafted again (BW-93)."""
    if event not in stages.DESK_EVENTS:
        raise HTTPException(422, "No such event")
    deps = request.app.state.deps
    now = deps.clock()
    workspace_id = workspace_of(request)
    k = holder_of(request).current
    with deps.session_factory() as session:
        lead = get_in_workspace(session, Lead, lead_id, workspace_id, with_for_update=True)
        if lead is None:
            raise HTTPException(404, "No such lead")
        session.add(
            LeadEvent(
                workspace_id=workspace_id,
                lead_id=lead_id,
                external_id=f"{stages.DESK_PREFIX}{uuid.uuid4()}",
                event=event,
                occurred_at=now,
            )
        )
        session.flush()
        stages.advance(session, lead, k, now)
        redraft.waiting(session, lead, now)
        session.commit()
    return RedirectResponse(f"/leads/{lead_id}", status_code=303)


@router.post("/leads/{lead_id}/handled")
def handled(request: Request, lead_id: int) -> Response:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        _require_lead(session, lead_id, workspace_of(request))
        actions.handled_outside(
            session,
            lead_id,
            now=deps.clock(),
            decided_by="desk",
            workspace_id=workspace_of(request),
        )
    return RedirectResponse("/", status_code=303)


def _require_lead(session: Session, lead_id: int, workspace_id: int) -> None:
    if get_in_workspace(session, Lead, lead_id, workspace_id) is None:
        raise HTTPException(404, "No such lead")


def _send_failed(
    request: Request,
    lead_id: int,
    failed: ChannelError,
    text: str | None,
    *,
    draft_view: str,
    without_buttons: bool = False,
) -> Response:
    """The lead page again, with why the channel didn't send and the owner's words kept in the
    box that sent them (`draft_view`), and their "Send without buttons" tick, so a retry sends
    what they chose. Not a redirect, which would lose those."""
    return _desk(
        request,
        lead_id,
        mode="lead",
        error=f"send_{failed.reason}",
        composer_text=text,
        without_buttons=without_buttons,
        status_code=502,
        draft_view=draft_view,
    )


def _sent(lead_id: int) -> Response:
    """Back to the chat the owner sent from, opened at the newest message, so they see the
    reply go out and can carry on, as in a messaging app (BW-62). "Handled outside" still goes
    to the list: nothing was sent, and the chat no longer needs them."""
    return RedirectResponse(f"/leads/{lead_id}", status_code=303)


def _refused(lead_id: int, code: str) -> Response:
    return RedirectResponse(f"/leads/{lead_id}?error={code}", status_code=303)


def _not_pending_code(status: str) -> str:
    if status == "superseded":
        return "superseded"
    if status == "expired":
        return "window_closed"
    return "already_decided"


def _card(draft: Draft, k: Knowledge, now: datetime) -> dict:
    """What the lead page shows about one pending draft: the reply card (BW-51)."""
    # Judged as the checks judged it, at the draft's own time, but against the knowledge now:
    # the marks and the verdict must agree even if the knowledge changed since it was drafted.
    if draft.reply:
        marks = mark_facts(draft.reply, draft.citations, k, draft.created_at)
        failures = [
            f.to_dict()
            for f in check_reply(
                draft.reply, draft.citations, draft.categories, k, draft.created_at
            )
        ]
    else:
        marks, failures = [], draft.check_failures
    notes_and_alerts = _notes_and_alerts(draft, failures)
    return {
        "id": draft.id,
        "lead_id": draft.lead_id,
        "name": _name(draft.lead),
        "waiting": _waiting(now - draft.created_at),
        "categories": draft.categories,
        "reply": draft.reply,
        # Tap buttons from the cited FAQ (BW-94): sent with the reply unless the owner leaves
        # them out.
        "buttons": list(draft.buttons or []),
        "needs_human_reason": draft.needs_human_reason,
        "error": draft.error,
        # A failed automatic send: shown beside the reply box at every width, since the lead
        # may already have this reply.
        "send_error": draft.send_error,
        **notes_and_alerts,
        "segments": _segments(draft.reply, marks),
        "marked": bool(marks),
        "headline": _fail_headline(marks) if notes_and_alerts["alerts"] else None,
        "citations": [_citation(c, k) for c in draft.citations],
        # "none" marks a draft held for a person without calling a model (a photo, say).
        "model": None if draft.model == "none" else draft.model,
        "model_label": model_label(draft.model),
    }


def _info(view: LeadView, chat: ChatSummary, k: Knowledge, now: datetime, zone: ZoneInfo) -> dict:
    """The chat info panel, less what the pending draft's card already holds: the lead's
    details, what the chat is about and how urgent it is, and what became of its past drafts."""
    lead = view.lead
    first = lead.created_at.astimezone(zone)
    rows = []
    if lead.channel == "whatsapp_cloud":
        rows.append(("Phone", f"+{lead.external_id}"))
    rows += [
        ("Channel", _CHANNELS.get(lead.channel, lead.channel.capitalize())),
        ("First contact", f"{day_label(lead.created_at, now, zone)}, {first:%H:%M}"),
        ("Messages", str(view.earlier + len(view.messages))),
        ("Source", _SOURCES.get(lead.source, lead.source.capitalize())),
    ]
    labels = {**{c.id: c.label for c in k.categories}, RESERVED_CATEGORY: OTHER_LABEL}
    categories = view.pending_draft.categories if view.pending_draft else chat.categories
    past = [d for d in reversed(view.drafts) if d.status != "pending"][:PAST_DRAFTS]
    return {
        "rows": rows,
        "categories": [labels.get(c, c) for c in categories or []],
        # Only an open chat has a priority worth reading; an answered one is low by definition.
        "priority": chat_priority(chat, k=k, now=now) if chat.open else None,
        "past": [_past_draft(d, now, zone) for d in past],
        "any_drafts": bool(view.drafts),
    }


# How the lead came to be about its offering, as the info panel says it (BW-74).
OFFERING_HOW = {
    "owner": "Chosen by you",
    "ad": "From an ad",
    "model": "Suggested by Wingman: confirm or change it",
    "current": "The current offering: change it if the lead is asking about another",
}


def _offering(link: lead_offerings.Link | None, k: Knowledge) -> dict:
    """The info panel's Offering section: what the lead is about, how, and the choices."""
    return {
        "id": link.offering_id if link else None,
        "name": link.offering.name if link else None,
        "how": link.how if link else None,
        "how_label": OFFERING_HOW[link.how] if link else None,
        "suggested": bool(link and link.suggested),
        "choices": [
            {"id": o.id, "label": o.name if o.status != "past" else f"{o.name} (past)"}
            for o in k.offerings
        ],
    }


def _stage(session: Session, lead: Lead, k: Knowledge) -> dict | None:
    """Where the lead is on the path, which facts about its offering it has received (BW-79),
    with Mark paid / Cancelled; None when there's no path."""
    if k.path is None:
        return None
    link = lead_offerings.current(session, lead.id, k, lead.workspace_id)
    facts = lead_facts.for_lead(session, lead, link.offering if link else None, k)
    view = stages.stage_view(k.path, lead)
    if view is not None and not view["removed"]:
        at = stages.index(k.path, lead.stage)
        view["position"] = f"Step {at + 1} of {len(k.path.stages)}"
        view["kind_label"] = "You do this" if view["kind"] == "human" else "Wingman proposes it"
    return {
        "current": view,
        "record": stages.DESK_EVENTS,
        "facts": _facts(facts),
        "proposal": _proposal(session, lead, k),
    }


def _conversion(session: Session, lead: Lead, k: Knowledge, now: datetime) -> dict | None:
    """Whether the lead converted for the offering it is on now (BW-82), with how and when."""
    row = conversions.current(session, lead, k)
    if row is None:
        return None
    zone = k.settings.zone
    return {
        "how": conversions.label(row),
        "when": f"{day_label(row.converted_at, now, zone)}, "
        f"{row.converted_at.astimezone(zone):%H:%M}",
        "iso": row.converted_at.isoformat(),
    }


def _can_send_template(lead: Lead, k: Knowledge) -> bool:
    """Whether the Desk offers "Send a template…", with or without a path (BW-81). Wingman
    sends templates only to leads on its own number; a relay lead's system does."""
    return lead.channel not in template_sends.NOT_SENDING and bool(template_sends.approved(k))


def _proposal(session: Session, lead: Lead, k: Knowledge) -> dict | None:
    """A template a stage proposes sending, waiting for the owner (BW-81)."""
    row = template_sends.pending(session, lead.id, lead.workspace_id)
    if row is None or row.source != "stage":
        return None
    template = template_sends.pick(k, row.template)
    stage = next((s for s in k.path.stages if s.id == row.stage), None) if k.path else None
    if template is None or stage is None or template_sends.stale(row, k):
        return None
    # Shown as it would go out now: an unchanged proposal follows the lead's offering.
    values = template_sends.fresh(session, row, lead, template, k)
    return {
        "id": row.id,
        "template": template.name,
        "stage": stage.name,
        "text": template_sends.render(template, values),
        "header_note": template_sends.header_note(template),
        "fields": template_sends.fields(template, values),
        "missing": template_sends.missing(template, values),
        "blocked_on": lead_facts.labels(template_sends.blocked_on(session, lead, stage, k)),
        "error": row.send_error,
    }


def _facts(facts: lead_facts.Facts | None) -> dict | None:
    """Facts seen and still to tell, for the Stage section; None without an offering."""
    if facts is None:
        return None
    return {
        "seen": lead_facts.labels(facts.seen),
        "next": facts.next_stage.name if facts.next_stage else None,
        "missing": lead_facts.labels(facts.missing),
        "blocked_on": lead_facts.labels(facts.blocked_on),
    }


# The most recent lead events the info panel lists.
LEAD_EVENTS = 10


def _lead_events(session: Session, lead: Lead, now: datetime, zone: ZoneInfo) -> list[dict]:
    """What the business's own system said happened to the lead (BW-73), newest first."""
    rows = session.scalars(
        for_workspace(select(LeadEvent), LeadEvent, lead.workspace_id)
        .where(LeadEvent.lead_id == lead.id)
        .order_by(LeadEvent.occurred_at.desc(), LeadEvent.id.desc())
        .limit(LEAD_EVENTS)
    )
    return [
        {
            "label": row.event.replace("_", " ").replace("-", " ").capitalize()
            + (" (on the Desk)" if row.external_id.startswith(stages.DESK_PREFIX) else ""),
            "when": f"{day_label(row.occurred_at, now, zone)}, "
            f"{row.occurred_at.astimezone(zone):%H:%M}",
            "iso": row.occurred_at.isoformat(),
        }
        for row in rows
    ]


def _past_draft(draft: Draft, now: datetime, zone: ZoneInfo) -> dict:
    """One line of "Past drafts": what became of it and when (when it was decided, else made)."""
    at = draft.decided_at or draft.created_at
    return {
        "outcome": _OUTCOMES.get(draft.status, draft.status),
        "status": draft.status,
        "when": f"{day_label(at, now, zone)}, {at.astimezone(zone):%H:%M}",
        "iso": at.isoformat(),
        "text": (draft.final_text or draft.reply or "").strip(),
    }


def _segments(text: str, marks: list[FactMark]) -> list[dict]:
    """The draft as pieces of plain text and marked facts, in order, for the template to
    escape and join: marks are never built as HTML strings."""
    pieces: list[dict] = []
    at = 0
    for m in marks:
        if m.start > at:
            pieces.append({"text": text[at : m.start], "mark": None})
        pieces.append({"text": text[m.start : m.end], "mark": m})
        at = m.end
    if at < len(text):
        pieces.append({"text": text[at:], "mark": None})
    return pieces


def _fail_headline(marks: list[FactMark]) -> str:
    """The red line under a draft whose checks failed: what is wrong, and what to do."""
    wrong: dict[str, int] = {}
    for m in marks:
        if not m.ok:
            wrong[m.kind] = wrong.get(m.kind, 0) + 1
    if not wrong:
        return "Checks failed. Read the draft carefully before sending."
    parts = []
    for kind, count in wrong.items():
        one, many = _KIND_WORDS[kind]
        number = _COUNT_WORDS.get(count, str(count)).lower()
        parts.append(f"{number} {one if count == 1 else many}")
    parts[0] = parts[0][0].upper() + parts[0][1:]
    what = parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"
    total = sum(wrong.values())
    verb = "doesn't" if total == 1 else "don't"
    return f"Checks failed. {what} {verb} match the knowledge: edit before sending."


def _quote(view, draft: Draft) -> str:
    """The lead's message the draft answers, quoted at the top of the card."""
    inbound = [m for m in view.messages if m.direction == "in"]
    covered = [m for m in inbound if m.id <= draft.covers_up_to_message_id]
    last = (covered or inbound or [None])[-1]
    if last is None:
        return ""
    return last.body if last.kind == "text" else _NOT_TEXT_SHORT


def _notes_and_alerts(
    draft: Draft, failures: list[dict[str, str]] | None = None
) -> dict[str, list[str]]:
    """Why a draft needs the owner, split by severity: `alerts` could make the reply wrong,
    `notes` only explain why a person decides. Each check detail is already a plain sentence.
    `failures` replaces the stored check failures (the card re-checks against knowledge now)."""
    alerts: list[str] = []
    notes: list[str] = [draft.needs_human_reason] if draft.needs_human_reason else []
    # The budget is a reason, already in the notes, and not a fault.
    if draft.error and draft.error != BUDGET_REACHED:
        alerts.append(f"The assistant couldn't write a reply ({draft.error}).")
    for f in draft.check_failures if failures is None else failures:
        text = f.get("detail") or f.get("code", "")
        (notes if f.get("code") in ROUTING_CODES else alerts).append(text)
    return {"alerts": alerts, "notes": notes}


def _chat_row(
    chat: ChatSummary,
    now: datetime,
    zone: ZoneInfo,
    selected_id: int | None,
    priority: Priority | None = None,
) -> dict:
    """One row of the chat list: who, their last message, when, how long they've waited and,
    for a waiting chat, its priority."""
    lead, last = chat.lead, chat.last_message
    if last is None:
        preview, at = "", lead.created_at
    else:
        at = last.created_at
        text = (last.body or "").strip() if last.kind == "text" else _NOT_TEXT_SHORT
        preview = text.splitlines()[0] if text else ""
    out = last is not None and last.direction == "out"
    name = _name(lead)
    return {
        "lead_id": lead.id,
        "name": name,
        "initials": avatar_initials(lead.display_name or lead.external_id),
        "colour": lead.id % AVATAR_COLOURS,
        "preview": preview,
        "when": chat_time(at, now, zone),
        "out": out,
        "delivery": last.delivery_status if out else None,
        "delivery_label": _DELIVERY.get(last.delivery_status or "") if out else None,
        # Only for a draft waiting on the owner; an unanswered chat with no draft yet is
        # still Wingman's turn.
        "waited": (
            _waiting(now - chat.waiting_since) if chat.waiting and chat.waiting_since else None
        ),
        "selected": lead.id == selected_id,
        "priority": priority,
        "unread": chat.unread,
    }


def chat_time(at: datetime, now: datetime, zone: ZoneInfo) -> str:
    """When a chat last moved, as a messenger says it: 10:42, Yesterday, Mon, 12 Dec, 12 Dec 2025.
    Days are the business's days, not UTC's."""
    local, today = at.astimezone(zone), now.astimezone(zone).date()
    days = (today - local.date()).days
    if days <= 0:
        return local.strftime("%H:%M")
    if days == 1:
        return "Yesterday"
    if days < 7:
        return local.strftime("%a")
    if local.year == today.year:
        return f"{local.day} {local.strftime('%b')}"
    return f"{local.day} {local.strftime('%b %Y')}"


def avatar_initials(name: str) -> str:
    """Up to two letters for a lead's avatar: first and last word of the name. A number with no
    name gives its last two digits."""
    words = [w for w in name.split() if w[:1].isalpha()]
    if words:
        picked = words if len(words) == 1 else [words[0], words[-1]]
        return "".join(w[0] for w in picked).upper()
    digits = [c for c in name if c.isdigit()]
    return "".join(digits[-2:]) or "?"


def _fact(entry_id: str, k: Knowledge) -> dict:
    """A cited knowledge entry as the owner would check it: its name and the facts in it."""
    entry = k.entry(entry_id)
    if isinstance(entry, Offering):
        symbol = k.settings.currency_symbols[0] if k.settings.currency_symbols else ""
        lines = []
        if entry.starts_at is not None:
            lines.append(_when(entry.starts_at.astimezone(k.settings.zone)))
        if entry.location:
            lines.append(entry.location)
        if entry.price is not None:
            lines.append(f"{symbol or k.settings.currency + ' '}{entry.price}")
        return {"title": entry.name, "kind": "Offering", "lines": lines}
    if isinstance(entry, Faq):
        return {"title": entry.question, "kind": "FAQ", "lines": []}
    if isinstance(entry, Section):
        return {"title": entry.title, "kind": "Business", "lines": []}
    return {"title": f"{entry_id} (not in the knowledge files)", "kind": "Unknown", "lines": []}


def _when(at: datetime) -> str:
    """Sat 19 Dec, 7 PM (or 7:30 PM), as an owner would say it."""
    hour = at.strftime("%I").lstrip("0")
    minutes = "" if at.minute == 0 else at.strftime(":%M")
    return f"{at.strftime('%a %d %b')}, {hour}{minutes} {at.strftime('%p')}"


def thread(
    view,
    now: datetime,
    zone: ZoneInfo,
    show: int,
    *,
    here: str | None = None,
    lead_side: str | None = None,
) -> list[dict]:
    """The conversation as a messenger draws it: a link to earlier messages, day separators,
    a line where the reply window closed, and bubbles grouped by side, the tail on the last.

    `here` is the page the "earlier messages" link adds to (the lead's Desk page by default).
    With `lead_side` (the business's name), the chat is drawn as the lead sees it, for the
    simulator: their own messages on the right, the business's on the left, and none of the
    owner's side (who sent a reply, ticks, the reply window)."""
    items: list[dict] = []
    if view.earlier:
        here = here or f"/leads/{view.lead.id}"
        joiner = "&" if "?" in here else "?"
        href = f"{here}{joiner}messages={show + PAGE_OF_MESSAGES}"
        items.append({"type": "earlier", "count": view.earlier, "href": href})
    day = None
    last_in = None
    for m in view.messages:
        closes = last_in + REPLY_WINDOW if last_in else None
        if closes and m.created_at > closes and lead_side is None:
            items.append(_window_closed(closes, zone))
            last_in = None
        local_day = m.created_at.astimezone(zone).date()
        if local_day != day:
            day = local_day
            items.append({"type": "day", "label": day_label(m.created_at, now, zone)})
        items.append(
            _bubble(m, view.lead, zone)
            if lead_side is None
            else _lead_bubble(m, lead_side, zone, view.lead.external_id)
        )
        if m.direction == "in":
            # Messages come in ID order, and an older one can be delivered late:
            # the window runs from the latest inbound seen so far.
            last_in = max(last_in, m.created_at) if last_in else m.created_at
    if last_in and now > last_in + REPLY_WINDOW and lead_side is None:
        items.append(_window_closed(last_in + REPLY_WINDOW, zone))
    _tails(items)
    return items


def _tails(items: list[dict]) -> None:
    """A bubble has the tail when the next line isn't a bubble from the same side."""
    for item, following in zip(items, [*items[1:], None], strict=False):
        if item["type"] == "message":
            item["tail"] = not (
                following
                and following["type"] == "message"
                and following["direction"] == item["direction"]
            )


def _bubble(m: Message, lead: Lead, zone: ZoneInfo) -> dict:
    out = m.direction == "out"
    return {
        "type": "message",
        "id": m.id,
        "direction": m.direction,
        # Who wrote it, as a screen reader says it.
        "who": _who(m.sender) if out else _name(lead),
        "by_wingman": out and m.sender == "assistant",
        "media": m.kind != "text",
        "body": m.body if m.kind == "text" else _MEDIA,
        "template": m.template,
        "buttons": list(m.buttons or []),
        "time": m.created_at.astimezone(zone).strftime("%H:%M"),
        "delivery": m.delivery_status,
        "delivery_label": _DELIVERY.get(m.delivery_status or ""),
        "delivery_error": (
            delivery_failure(m.delivery_error_code) if m.delivery_status == "failed" else None
        ),
    }


def _lead_bubble(m: Message, business: str, zone: ZoneInfo, lead: str) -> dict:
    """A message as the lead sees it: theirs on the right ("out"), the business's on the left.
    A reply's tap buttons (BW-94) can be tapped: each sends its title as the lead's message."""
    mine = m.direction == "in"
    return {
        "type": "message",
        "id": m.id,
        "direction": "out" if mine else "in",
        "who": "You" if mine else business,
        "media": m.kind != "text",
        "body": m.body if m.kind == "text" else _PHOTO,
        "time": m.created_at.astimezone(zone).strftime("%H:%M"),
        "buttons": [] if mine else list(m.buttons or []),
        "tap_as": lead,
    }


def _window_closed(at: datetime, zone: ZoneInfo) -> dict:
    local = at.astimezone(zone)
    return {"type": "system", "text": f"Reply window closed {local.day} {local:%b, %H:%M}"}


def day_label(at: datetime, now: datetime, zone: ZoneInfo) -> str:
    """A day separator: Today, Yesterday, the weekday within the week, else the date. Days are
    the business's days."""
    local, today = at.astimezone(zone), now.astimezone(zone).date()
    days = (today - local.date()).days
    if days <= 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if days < 7:
        return local.strftime("%A")
    if local.year == today.year:
        return f"{local:%a} {local.day} {local:%b}"
    return f"{local:%a} {local.day} {local:%b %Y}"


def _contact(lead: Lead) -> str:
    """The header's second line: the lead's number when the channel has one, and the channel."""
    if lead.channel == "whatsapp_cloud":
        return f"+{lead.external_id} · WhatsApp"
    return _CHANNELS.get(lead.channel, lead.channel.capitalize())


def _window(lead: Lead, now: datetime) -> dict:
    """How long free text can still be sent, for the header."""
    if lead.last_inbound_at is None or now - lead.last_inbound_at > REPLY_WINDOW:
        return {"state": "closed", "text": "Window closed"}
    left = lead.last_inbound_at + REPLY_WINDOW - now
    hours = int(left.total_seconds() // 3600)
    text = f"Window closes in {hours} h" if hours else f"Window closes in {_waiting(left)}"
    return {"state": "closing" if left <= _CLOSING_SOON else "open", "text": text}


def _name(lead: Lead) -> str:
    return lead.display_name or lead.external_id


def _who(sender: str) -> str:
    names = {"lead": "Lead", "assistant": "Wingman", "owner": "You", "api": "Your system"}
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


def _interest(lead) -> dict | None:
    """How interested the lead looks and why (BW-76), or None until first worked out."""
    if lead.interest is None:
        return None
    return {
        "level": lead.interest,
        "label": lead.interest.capitalize(),
        "reasons": list(lead.interest_reasons or []),
    }


def _signal(signal, k: Knowledge) -> dict:
    listed = k.signal(signal.type) or next(
        (s for s in BUILTIN_SIGNALS if s.id == signal.type), None
    )
    label = listed.label if listed else signal.type.replace("_", " ").capitalize()
    if signal.kind:
        label += f": {signal.kind}"
    return {
        "type": signal.type,
        "label": label,
        "strength": signal.strength,
        "quote": signal.quote,
    }
