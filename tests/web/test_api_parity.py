"""Every dashboard action has an API (BW-92).

Each dashboard route that changes something is mapped here to the API route that does the
same, or listed as dashboard-only with the reason. A new dashboard action fails this test until
it gets an API route (or a reason): nothing the dashboard can do is left out of the API.
"""

import pytest
from fastapi.routing import APIRoute
from world import World

from wingman_leads.web import api, github_webhook, simulator, webhooks

KEY = "wk_test_0123456789abcdef0123456789abcdef"

# (method, dashboard path) → (method, API path).
MAPPED: dict[tuple[str, str], tuple[str, str]] = {
    # The Desk.
    ("POST", "/drafts/{draft_id}/send"): ("POST", "/api/drafts/{draft_id}/send"),
    ("POST", "/leads/{lead_id}/reply"): ("POST", "/api/leads/{ref}/reply"),
    ("POST", "/leads/{lead_id}/handled"): ("POST", "/api/leads/{ref}/handled-outside"),
    ("POST", "/leads/{lead_id}/offering"): ("POST", "/api/leads/{ref}/offering"),
    ("POST", "/leads/{lead_id}/events"): ("POST", "/api/leads/events"),
    ("POST", "/leads/{lead_id}/conversions"): ("POST", "/api/leads/conversions"),
    ("POST", "/leads/{lead_id}/templates"): ("POST", "/api/leads/templates"),
    (
        "POST",
        "/leads/{lead_id}/templates/{send_id}",
    ): ("POST", "/api/leads/{ref}/templates/proposals/{proposal_id}/send"),
    # The call brief.
    ("POST", "/leads/{lead_id}/brief/notes"): ("PUT", "/api/leads/{ref}/brief/notes"),
    ("POST", "/leads/{lead_id}/brief/opening"): ("POST", "/api/leads/{ref}/brief/opening"),
    ("POST", "/leads/{lead_id}/outcome"): ("POST", "/api/leads/outcomes"),
    # Settings.
    ("POST", "/settings/categories/{category_id}/mode"): (
        "PUT",
        "/api/settings/categories/{category_id}/mode",
    ),
    ("POST", "/settings/stages/{stage_id}/mode"): ("PUT", "/api/settings/stages/{stage_id}/mode"),
    ("POST", "/settings/drafting"): ("PUT", "/api/settings/drafting"),
    ("POST", "/settings/reply-wait"): ("PUT", "/api/settings/reply-wait"),
    ("POST", "/settings/reply-wait/clear"): ("PUT", "/api/settings/reply-wait"),
    ("POST", "/settings/reload"): ("POST", "/api/knowledge/reload"),
    ("POST", "/settings/whatsapp/check"): ("POST", "/api/settings/whatsapp/check"),
    # The knowledge.
    ("POST", "/knowledge/edit"): ("PUT", "/api/knowledge/files/{name}"),
    ("POST", "/knowledge/form"): ("PUT", "/api/knowledge/files/{name}"),
    ("POST", "/knowledge/templates/refresh"): ("POST", "/api/knowledge/templates/refresh"),
    ("POST", "/knowledge/versions/{version_id}/restore"): (
        "POST",
        "/api/knowledge/versions/{version_id}/restore",
    ),
    ("POST", "/knowledge/draft/discard"): ("DELETE", "/api/knowledge/draft"),
    ("POST", "/knowledge/draft/try"): ("POST", "/api/knowledge/draft/try"),
    ("POST", "/knowledge/draft/publish"): ("POST", "/api/knowledge/draft/publish"),
    # Setup.
    ("POST", "/setup/run"): ("POST", "/api/setup/runs"),
    ("POST", "/setup/{pid}/approve"): (
        "POST",
        "/api/setup/proposals/{proposal_id}/items/{item}/approve",
    ),
    ("POST", "/setup/{pid}/reject"): (
        "POST",
        "/api/setup/proposals/{proposal_id}/items/{item}/reject",
    ),
    ("POST", "/setup/drafts"): ("POST", "/api/setup/template-drafts"),
    ("POST", "/setup/drafts/{did}"): ("PUT", "/api/setup/template-drafts/{draft_id}"),
    ("POST", "/setup/drafts/{did}/regenerate"): (
        "POST",
        "/api/setup/template-drafts/{draft_id}/regenerate",
    ),
    ("POST", "/setup/drafts/{did}/approve"): (
        "POST",
        "/api/setup/template-drafts/{draft_id}/approve",
    ),
    ("POST", "/setup/drafts/{did}/submit"): (
        "POST",
        "/api/setup/template-drafts/{draft_id}/submit",
    ),
    ("POST", "/setup/drafts/{did}/discard"): (
        "POST",
        "/api/setup/template-drafts/{draft_id}/discard",
    ),
    ("POST", "/setup/check-templates"): ("POST", "/api/setup/template-drafts/check"),
    # Only with the host's admin key: a workspace's key that could make keys would let a leaked
    # one keep access after it is revoked, and mustn't be able to revoke the business's others.
    ("POST", "/settings/api-keys"): ("POST", "/api/admin/workspaces/{slug}/keys"),
    ("POST", "/settings/api-keys/{key_id}/revoke"): (
        "DELETE",
        "/api/admin/workspaces/{slug}/keys/{key_id}",
    ),
    # The Workspaces page (BW-126): the host's, as the admin API is.
    ("POST", "/workspaces"): ("POST", "/api/admin/workspaces"),
    ("POST", "/workspaces/{slug}/settings"): ("PUT", "/api/admin/workspaces/{slug}/settings"),
    ("POST", "/workspaces/{slug}/keys"): ("POST", "/api/admin/workspaces/{slug}/keys"),
    ("POST", "/workspaces/{slug}/keys/{key_id}/revoke"): (
        "DELETE",
        "/api/admin/workspaces/{slug}/keys/{key_id}",
    ),
    ("POST", "/workspaces/{slug}/suspend"): ("POST", "/api/admin/workspaces/{slug}/suspend"),
    ("POST", "/workspaces/{slug}/resume"): ("POST", "/api/admin/workspaces/{slug}/resume"),
}

# (method, dashboard path) → why it has no API route.
DASHBOARD_ONLY: dict[tuple[str, str], str] = {
    ("POST", "/login"): "Signs a person in to the dashboard; the API uses keys, not sessions.",
    ("POST", "/logout"): "Ends a dashboard session; the API has none.",
    ("POST", "/workspace"): "Which workspace the dashboard shows (BW-126), kept in its session; "
    "an API call's workspace is its key's.",
    ("POST", "/webhooks/whatsapp"): "Meta's webhook into Wingman, not a dashboard action.",
    ("POST", "/webhooks/whatsapp/{webhook_token}"): "The same, for one workspace's number.",
    ("POST", "/webhooks/github"): "GitHub's webhook into Wingman (BW-112), signed with "
    "KNOWLEDGE_WEBHOOK_SECRET, not a dashboard action; Reload is the API's way to sync now "
    "(POST /api/knowledge/reload).",
    ("POST", "/simulator/send"): "The simulator, for trying Wingman out; off in production.",
    ("POST", "/simulator/run-due"): "The simulator, for trying Wingman out; off in production.",
}

CHANGING = {"POST", "PUT", "PATCH", "DELETE"}


def _routes(routes) -> list[APIRoute]:
    """Every route, including those inside included routers."""
    found = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append(route)
        elif hasattr(route, "original_router"):
            found += _routes(route.original_router.routes)
        elif hasattr(route, "routes"):
            found += _routes(route.routes)
    return found


@pytest.fixture(scope="module")
def dashboard(tmp_path_factory) -> set[tuple[str, str]]:
    world = World(tmp_path_factory.mktemp("parity"), api_key=KEY)
    # The webhooks (WhatsApp's, GitHub's) and the simulator are only on the app when set up.
    routes = _routes(world.client.app.routes) + _routes(webhooks.router.routes)
    routes += _routes(github_webhook.router.routes)
    routes += _routes(simulator.router.routes)
    world.engine.dispose()
    return {
        (method, r.path)
        for r in routes
        if not r.path.startswith(api.PREFIX)
        for method in r.methods & CHANGING
    }


def _api() -> set[tuple[str, str]]:
    return {
        (method, r.path)
        for part in api._routers()
        for r in _routes(part.routes)
        for method in r.methods
    }


def test_every_changing_dashboard_route_has_an_api_route_or_a_reason(dashboard):
    unexplained = sorted(dashboard - set(MAPPED) - set(DASHBOARD_ONLY))
    assert unexplained == [], (
        "These dashboard actions have no API route: add one and map it in MAPPED, or say in "
        f"DASHBOARD_ONLY why it can't have one: {unexplained}"
    )


def test_every_mapped_api_route_exists(dashboard):
    missing = sorted({target for target in MAPPED.values() if target not in _api()})
    assert missing == []


def test_no_entry_is_left_for_a_route_that_is_gone(dashboard):
    stale = sorted((set(MAPPED) | set(DASHBOARD_ONLY)) - dashboard)
    assert stale == []
    assert not set(MAPPED) & set(DASHBOARD_ONLY)
    assert all(reason.strip() for reason in DASHBOARD_ONLY.values())
