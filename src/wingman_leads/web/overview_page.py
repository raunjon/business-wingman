"""The Overview page: in ten seconds, what needs the owner and what has been happening.

Counts of open chats (each opening the Leads page filtered to match), the most urgent
high-priority chats, the newest chats, open chats by category, and conversations → converted
per offering (BW-82). Refreshes itself every 30 s
while open. Loads in a fixed number of queries, however many leads. Needs a logged-in session.
"""

from datetime import timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import Response

from wingman_leads.core import conversions, priority
from wingman_leads.core.categories import tag
from wingman_leads.core.priority import chat_priority, duration
from wingman_leads.core.stats import PERIODS, Numbers, overview_numbers
from wingman_leads.core.views import ChatFilter, all_chats, count_chats, open_by_category
from wingman_leads.web.leads_page import chat_row, start_of_day
from wingman_leads.web.page_workspace import DASHBOARD, holder_of, workspace_of

router = APIRouter(dependencies=DASHBOARD)

HIGH_SHOWN = 5
RECENT_SHOWN = 8


@router.get("/overview")
def overview(request: Request) -> Response:
    deps = request.app.state.deps
    workspace_id = workspace_of(request)
    k = holder_of(request).current
    now = deps.clock()
    rules = priority.rules(k, now)
    today = start_of_day(now, k.settings.zone)
    with deps.session_factory() as session:
        tiles = [
            {
                "label": label,
                "count": count_chats(
                    session, filters=filters, rules=rules, workspace_id=workspace_id
                ),
                "url": _leads_url(params),
            }
            for _key, label, filters, params in tile_filters(today)
        ]
        urgent = all_chats(
            session,
            filters=ChatFilter(priority="high"),
            rules=rules,
            page=1,
            per_page=HIGH_SHOWN,
            order="urgent",
            workspace_id=workspace_id,
        )
        high = [
            {
                "lead_id": c.lead.id,
                "name": c.lead.display_name or c.lead.external_id,
                "reasons": chat_priority(c, k=k, now=now).reasons,
                "waiting": duration(now - c.waiting_since) if c.waiting_since else None,
            }
            for c in urgent
        ]
        recent = [
            chat_row(c, k, now)
            for c in all_chats(session, page=1, per_page=RECENT_SHOWN, workspace_id=workspace_id)
        ]
        categories = []
        for category_id, n in open_by_category(session, workspace_id).items():
            t = tag(k, category_id)
            categories.append(
                {
                    "label": t.label,
                    "sensitive": t.sensitive,
                    "count": n,
                    # The Leads filter only knows today's categories, so a removed one has no link.
                    "url": None
                    if t.removed
                    else _leads_url({"status": "open", "category": category_id}),
                }
            )
        numbers = overview_numbers(
            session, now=now, zone=k.settings.zone, workspace_id=workspace_id
        )
        funnels, all_leads = conversions.funnels(session, k, workspace_id=workspace_id)
    high_total = tiles[3]["count"]
    context = {
        "tiles": tiles,
        "high": high,
        "more_high_url": _leads_url({"priority": "high"}) if high_total > len(high) else None,
        "high_total": high_total,
        "recent": recent,
        "categories": categories,
        "periods": [("today", "Today"), ("week", "Last 7 days")],
        "numbers": _number_rows(numbers),
        "funnels": funnels,
        "all_leads": all_leads,
        "updated": now.astimezone(k.settings.zone).strftime("%H:%M"),
    }
    return request.app.state.templates.TemplateResponse(request, "overview.html", context)


def tile_filters(today) -> list[tuple[str, str, ChatFilter, dict[str, str]]]:
    """The Overview's counts: (API name, label, filter, Leads page query). Shared with
    `GET /api/metrics/overview`, so both count the same chats."""
    return [
        ("open", "Open chats", ChatFilter(status="open"), {"status": "open"}),
        ("waiting", "Waiting for you", ChatFilter(status="waiting"), {"status": "waiting"}),
        (
            "unanswered",
            "Not answered yet",
            ChatFilter(status="unanswered"),
            {"status": "unanswered"},
        ),
        ("high_priority", "High priority", ChatFilter(priority="high"), {"priority": "high"}),
        ("new_today", "New leads today", ChatFilter(created_since=today), {"new": "today"}),
    ]


def _number_rows(numbers: dict[str, Numbers]) -> list[dict]:
    """The "How it's going" table: one row per number, a cell per period."""
    rows = [
        ("New leads", lambda n: n.new_leads),
        ("Messages in", lambda n: n.messages_in),
        ("Messages out", lambda n: n.messages_out),
        ("Median time to first reply", lambda n: _span(n.median_first_reply)),
        ("Sent as drafted", lambda n: n.replies["as_drafted"]),
        ("Edited, then sent", lambda n: n.replies["edited"]),
        ("Written by you", lambda n: n.replies["by_owner"]),
        ("Sent automatically", lambda n: n.replies["automatic"]),
        ("Reply window closed with no reply", lambda n: n.windows_missed),
    ]
    return [{"label": label, "cells": [get(numbers[p]) for p in PERIODS]} for label, get in rows]


def _span(span: timedelta | None) -> str:
    """A wait as the owner would say it; "—" when there is none to measure."""
    if span is None:
        return "—"
    if span < timedelta(minutes=1):
        return f"{int(span.total_seconds())} s"
    return duration(span)


def _leads_url(params: dict[str, str]) -> str:
    return f"/leads?{urlencode(params)}"
