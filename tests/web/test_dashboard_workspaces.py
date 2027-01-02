"""The dashboard shows one workspace at a time (BW-126): two made over the admin API beside the
default one, each with its own knowledge, channels and leads."""

import ast
import base64
import html
import json
import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_workspace_channels import ADMIN_KEY, Net, admin, deps, make, rows, signed_by
from test_workspace_knowledge import write_folder
from world import World, result

from wingman_leads.assistant.drafter import FakeDrafter
from wingman_leads.core.worker import process_due
from wingman_leads.db.models import (
    CategorySetting,
    Draft,
    Event,
    KnowledgeVersion,
    Message,
    TemplateDraft,
    Workspace,
)
from wingman_leads.web import app as app_module
from wingman_leads.web import page_workspace

SRC = Path(app_module.__file__).parent.parent
TEMPLATES = SRC / "web" / "templates"
BOOSTED = {"HX-Request": "true", "HX-Boosted": "true"}


@pytest.fixture
def net(monkeypatch) -> Net:
    net = Net()
    monkeypatch.setattr(app_module, "httpx", SimpleNamespace(Client=net.client))
    return net


@pytest.fixture
def world(tmp_path, net):
    w = World(
        tmp_path,
        settings={
            "wingman_admin_key": ADMIN_KEY,
            "wingman_secrets_key": base64.b64encode(b"k" * 32).decode(),
            "public_base_url": "https://wingman.example.com",
            "knowledge_root": tmp_path / "workspaces",
            "offerings_saved_copy": tmp_path / "data" / "offerings.json",
        },
    )
    with w.factory() as session:
        session.add(Workspace(id=1, slug="default", name="Default", status="active"))
        session.commit()
    w.root = tmp_path / "workspaces"
    w.client.base_url = "https://testserver"  # the session cookie is Secure on https
    w.login()
    yield w
    deps(w).holders.stop()
    w.engine.dispose()


@pytest.fixture
def two(world):
    for slug in ("acme", "bolt"):
        write_folder(world.root / slug, slug)
    return make(world, "acme"), make(world, "bolt")


def switch(world, slug: str, **data):
    response = world.client.post("/workspace", data={"slug": slug, **data})
    assert response.status_code == 303, response.text
    return response


def lead_in(world, space, name: str, n: int = 1) -> int:
    stored = world.client.post(
        "/api/messages/inbound",
        headers=space.key,
        json={
            "external_lead_id": name,
            "external_message_id": f"{name}-m{n}",
            "kind": "text",
            "body": f"{name} asks the price",
            "display_name": name,
        },
    )
    assert stored.status_code == 200, stored.text
    return stored.json()["lead_id"]


def draft_in(world, space) -> int:
    world.clock.at += timedelta(seconds=60)
    d = deps(world)
    with world.factory() as session:
        [draft_id] = process_due(
            session,
            now=world.clock(),
            knowledge=d.holders.get(space.id).current,
            drafter=FakeDrafter([result(citations=[])]),
            core=d.core_for(space.id),
            notifier=d.notifier_for(space.id),
            base_url="https://wingman.example.com",
            clock=world.clock,
        )
    return draft_id


def mark(space) -> dict[str, str]:
    """What a form on a page of the workspace carries."""
    return {page_workspace.FIELD: str(space.id)}


def live_url(page: str) -> str:
    return html.unescape(re.search(r'id="live"[^>]*hx-get="([^"]+)"', page).group(1))


# ---------------------------------------------------------------- the switcher


def test_with_only_the_default_workspace_there_is_no_switcher_and_no_mark(world):
    world.inbound()
    for path in ("/", "/overview", "/leads", "/knowledge", "/setup", "/settings", "/leads/1"):
        page = world.client.get(path)
        assert page.status_code == 200, path
        assert "workspace-switch" not in page.text
        assert page_workspace.FIELD not in page.text
        assert page_workspace.HEADER not in page.text
        assert "ws=" not in live_url(page.text)


def test_the_switcher_names_the_workspace_and_lists_active_and_suspended(world, two):
    admin(world, "post", "/bolt/suspend")
    switch(world, "acme")

    page = world.client.get("/").text

    assert '<span class="workspace-name">Acme</span>' in page
    active, suspended = page.split('id="workspaces-suspended"')
    assert 'value="default"' in active and 'value="acme" aria-current="true"' in active
    assert 'value="bolt"' in suspended and 'value="bolt"' not in active


def test_an_unknown_workspace_is_404_and_changes_nothing(world, two):
    switch(world, "acme")
    assert world.client.post("/workspace", data={"slug": "nope"}).status_code == 404
    assert '<span class="workspace-name">Acme</span>' in world.client.get("/").text


def test_switching_needs_a_login(world, two):
    world.client.post("/logout")
    response = world.client.post("/workspace", data={"slug": "acme"})
    assert response.status_code == 303 and response.headers["location"].startswith("/login")


@pytest.mark.parametrize("bad", ["//evil.example", "https://evil.example", "/\\evil.example", ""])
def test_a_switch_only_goes_on_to_a_page_here(world, two, bad):
    assert switch(world, "acme", next=bad).headers["location"] == "/"
    assert switch(world, "acme", next="/leads").headers["location"] == "/leads"


# ---------------------------------------------------------------- every page is one workspace's


def test_every_page_lists_only_the_chosen_workspaces_rows(world, two):
    acme, bolt = two
    lead_in(world, acme, "Ravi-of-acme")
    bolts = lead_in(world, bolt, "Meera-of-bolt")
    world.inbound(name="Asha-of-default")
    switch(world, "bolt")

    pages = [
        "/",
        "/overview",
        "/leads",
        "/knowledge",
        "/knowledge/live",
        "/knowledge/versions",
        "/knowledge/templates",
        "/knowledge/edit?file=business.md",
        "/setup",
        "/settings",
        "/simulator",
        f"/leads/{bolts}",
        f"/leads/{bolts}/brief",
    ]
    for path in pages:
        page = world.client.get(path)
        assert page.status_code == 200, (path, page.text)
        assert "Ravi-of-acme" not in page.text, path
        assert "Asha-of-default" not in page.text, path
        assert "acme1" not in page.text, path
    for path in ("/", "/leads", f"/leads/{bolts}"):
        assert "Meera-of-bolt" in world.client.get(path).text


def test_a_url_to_another_workspaces_lead_is_404_with_a_way_to_switch(world, two):
    acme, _ = two
    lead = lead_in(world, acme, "Ravi")
    switch(world, "bolt")

    for path in (f"/leads/{lead}", f"/leads/{lead}/brief"):
        page = world.client.get(path)
        assert page.status_code == 404
        assert "Ravi" not in page.text
        assert "Switch to Acme" in page.text and f'name="next" value="{path}"' in page.text

    assert switch(world, "acme", next=f"/leads/{lead}").headers["location"] == f"/leads/{lead}"
    assert "Ravi" in world.client.get(f"/leads/{lead}").text


def test_other_rows_of_another_workspace_are_404_too(world, two):
    acme, _ = two
    with world.factory() as session:
        version = session.scalars(
            select(KnowledgeVersion.id).where(KnowledgeVersion.workspace_id == acme.id)
        ).first()
        draft = TemplateDraft(workspace_id=acme.id, purpose="follow_up")
        session.add(draft)
        session.commit()
        did = draft.id
    paths = [f"/setup/drafts/{did}"]
    if version is not None:
        paths.append(f"/knowledge/versions/{version}")
    switch(world, "bolt")
    for path in paths:
        page = world.client.get(path)
        assert page.status_code == 404 and "Switch to Acme" in page.text, path


def test_a_row_nobody_has_is_the_404_it_always_was(world, two):
    page = world.client.get("/leads/999")
    assert page.status_code == 404 and "Switch to" not in page.text


def test_settings_are_saved_for_the_chosen_workspace_only(world, two):
    _, bolt = two
    switch(world, "bolt")
    saved = world.client.post(
        "/settings/categories/price/mode", data={"mode": "auto", **mark(bolt)}
    )
    assert saved.status_code in (200, 303), saved.text
    with world.factory() as session:
        found = session.scalars(select(CategorySetting)).all()
        assert {(r.workspace_id, r.mode) for r in found} == {(bolt.id, "auto")}


@pytest.mark.parametrize("over_api", [True, False])
def test_a_settings_change_is_told_to_an_events_address_however_it_was_set(world, over_api):
    write_folder(world.root / "bolt", "bolt")
    bolt = make(world, "bolt", events=not over_api)
    if over_api:
        events = {"url": "https://bolt.example/events", "secret": bolt.events_secret}
        put = world.client.put(
            "/api/integration", headers=bolt.key, json={"relay": None, "events": events}
        )
        assert put.status_code == 200, put.text
    switch(world, "bolt")
    changes = {
        "/settings/categories/price/mode": {"mode": "auto"},
        "/settings/reply-wait": {"seconds": "5"},
    }
    for path, data in changes.items():
        saved = world.client.post(path, data={**data, **mark(bolt)})
        assert saved.status_code == 303, saved.text
    told = rows(world, Event, Event.type == "settings.changed", Event.workspace_id == bolt.id)
    changed = [e.payload["data"]["setting"] for e in told]
    assert changed == ["category_mode", "reply_wait"]


# ---------------------------------------------------------------- the Desk sends as its workspace


def test_an_approval_goes_out_through_its_own_channel_and_records_its_rows(world, net, two):
    acme, bolt = two
    lead_in(world, acme, "Ravi")
    lead = lead_in(world, bolt, "Meera")
    draft = draft_in(world, bolt)
    switch(world, "bolt")
    page = world.client.get(f"/leads/{lead}").text
    assert f'name="{page_workspace.FIELD}" value="{bolt.id}"' in page

    sent = world.client.post(f"/drafts/{draft}/send", data=mark(bolt))

    assert sent.status_code == 303, sent.text
    [out] = net.to("bolt.example/send")
    assert signed_by(out, bolt.relay_secret)
    assert "Meera" in json.dumps(json.loads(out.content))
    assert net.to("acme.example/send") == []
    [message] = rows(world, Message, Message.direction == "out")
    assert (message.workspace_id, message.lead_id) == (bolt.id, lead)
    assert rows(world, Draft, Draft.id == draft)[0].status == "sent"


def test_a_page_left_open_on_another_workspace_can_send_nothing(world, net, two):
    acme, bolt = two
    lead = lead_in(world, acme, "Ravi")
    draft = draft_in(world, acme)
    switch(world, "bolt")

    for marked in (mark(acme), {}):
        for path in (f"/drafts/{draft}/send", f"/leads/{lead}/reply"):
            refused = world.client.post(path, data={"text": "Hello", **marked})
            assert refused.status_code == 409
            assert "Nothing was changed" in refused.text
    refused = world.client.post("/settings/reply-wait", data={"seconds": "5", **mark(acme)})
    assert refused.status_code == 409 and "Switch to Acme" in refused.text
    assert net.to("/send") == []
    assert rows(world, Draft, Draft.id == draft)[0].status == "pending"


def test_a_lead_of_another_workspace_cant_be_written_to_with_a_right_mark(world, net, two):
    acme, bolt = two
    lead = lead_in(world, acme, "Ravi")
    draft = draft_in(world, acme)
    switch(world, "bolt")
    for path in (f"/drafts/{draft}/send", f"/leads/{lead}/reply", f"/leads/{lead}/handled"):
        assert world.client.post(path, data={"text": "Hi", **mark(bolt)}).status_code == 404, path
    assert net.to("/send") == []


def test_a_suspended_workspace_can_be_read_and_not_changed(world, net, two):
    _, bolt = two
    lead = lead_in(world, bolt, "Meera")
    draft = draft_in(world, bolt)
    switch(world, "bolt")
    admin(world, "post", "/bolt/suspend")

    assert "Meera" in world.client.get(f"/leads/{lead}").text
    refused = world.client.post(f"/drafts/{draft}/send", data=mark(bolt))

    assert refused.status_code == 409 and "is suspended" in refused.text
    assert "/workspaces/bolt" in refused.text
    assert net.to("/send") == []


def test_a_refused_htmx_action_says_so_on_the_page(world, two):
    """htmx leaves an error's answer out of the page unless desk.js lets it in."""
    _, bolt = two
    switch(world, "bolt")
    admin(world, "post", "/bolt/suspend")
    htmx = {"HX-Request": "true", page_workspace.HEADER: str(bolt.id)}

    for path in ("/simulator/send", "/simulator/run-due"):
        refused = world.client.post(path, data={"text": "Hi", "lead_name": "Asha"}, headers=htmx)
        assert refused.status_code == 409
        assert refused.headers[page_workspace.REFUSED] == "1"
        assert refused.headers["HX-Retarget"] == "body"
        assert refused.headers["HX-Reswap"] == "beforeend"
        # Only the notice, not a page inside the page.
        assert "<html" not in refused.text and 'id="refused-notice"' in refused.text
        assert "is suspended" in refused.text and "/workspaces/bolt" in refused.text
    script = (SRC / "web" / "static" / "desk.js").read_text()
    assert f'getResponseHeader("{page_workspace.REFUSED}")' in script


def test_a_refused_htmx_action_of_another_workspace_has_the_poller_say_so(world, two):
    acme, _ = two
    switch(world, "bolt")
    refused = world.client.post(
        "/simulator/run-due", headers={"HX-Request": "true", page_workspace.HEADER: str(acme.id)}
    )
    assert refused.status_code == 409 and refused.headers["HX-Trigger"] == "wingman:changed"
    assert page_workspace.REFUSED not in refused.headers


def test_a_refused_poll_of_another_workspace_doesnt_start_itself_again(world, two):
    """Knowledge's and Setup's pollers ask on `wingman:changed`: a refusal that sent it would have
    a page left open ask without end."""
    acme, _ = two
    switch(world, "bolt")
    for path, template in (("/knowledge/live", "knowledge.html"), ("/setup/live", "setup.html")):
        [poller] = re.findall(rf'<div hidden hx-get="{path}.*', (TEMPLATES / template).read_text())
        assert "wingman:changed from:document" in poller
        refused = world.client.get(
            f"{path}?s=x", headers={"HX-Request": "true", page_workspace.HEADER: str(acme.id)}
        )
        assert refused.status_code == 409, path
        assert not [h for h in refused.headers if h.lower().startswith("hx-")]


def test_a_refused_htmx_action_shows_knowledge_that_isnt_ready_and_a_poll_stays_quiet(world):
    bolt = make(world, "bolt")  # no folder
    switch(world, "bolt")
    htmx = {"HX-Request": "true", page_workspace.HEADER: str(bolt.id)}
    refused = world.client.post("/simulator/run-due", headers=htmx)
    assert refused.status_code == 409 and refused.headers[page_workspace.REFUSED] == "1"
    assert "file is missing" in refused.text
    poll = world.client.get("/knowledge/live?s=x", headers=htmx)
    assert poll.status_code == 409 and page_workspace.REFUSED not in poll.headers


def test_knowledge_that_isnt_ready_says_why_and_the_other_pages_go_on(world):
    write_folder(world.root / "acme", "acme")
    make(world, "bolt")  # no folder
    switch(world, "bolt")

    page = world.client.get("/knowledge")
    assert page.status_code == 409 and "knowledge isn't ready" in page.text.replace("&#39;", "'")
    boosted = world.client.get("/knowledge", headers=BOOSTED)
    assert boosted.headers["HX-Redirect"] == "/knowledge"
    assert world.client.get("/workspaces/bolt").status_code == 200
    switch(world, "default")
    assert world.client.get("/knowledge").status_code == 200


# ---------------------------------------------------------------- live updates


def test_a_change_in_one_workspace_doesnt_redraw_a_page_on_another(world, two):
    acme, bolt = two
    lead_in(world, acme, "Ravi")
    lead_in(world, bolt, "Meera")
    switch(world, "bolt")
    url = live_url(world.client.get("/").text)
    assert f"ws={bolt.id}" in url
    assert world.client.get(url).status_code == 204

    lead_in(world, acme, "Ravi", n=2)
    assert world.client.get(url).status_code == 204

    lead_in(world, bolt, "Meera", n=2)
    redrawn = world.client.get(url)
    assert redrawn.status_code == 200 and "Meera" in redrawn.text


def test_a_page_of_another_workspace_gets_a_notice_and_keeps_what_was_typed(world, two):
    acme, bolt = two
    lead = lead_in(world, acme, "Ravi")
    switch(world, "acme")
    url = live_url(world.client.get(f"/leads/{lead}").text)
    switch(world, "bolt")
    lead_in(world, acme, "Ravi", n=2)

    notice = world.client.get(url)

    # Only the poller's own element: no thread, list or composer to swap over what is typed.
    assert notice.status_code == 200
    assert notice.text.strip().startswith('<div id="live"')
    assert "hx-swap-oob" not in notice.text and "Ravi" not in notice.text
    assert "Switch back to Acme" in notice.text

    # Back on acme, from the notice: no page load, and the poller catches up.
    back = world.client.post("/workspace", data={"slug": "acme"}, headers={"HX-Request": "true"})
    assert back.status_code == 204 and back.headers["HX-Trigger"] == "wingman:changed"
    caught_up = world.client.get(live_url(notice.text))
    assert caught_up.status_code == 200 and "Ravi asks the price" in caught_up.text


def test_the_stream_is_of_the_workspace_the_page_names():
    script = (SRC / "web" / "static" / "desk.js").read_text()
    assert 'new EventSource("/events" + (of ? "?ws=" + encodeURIComponent(of) : ""))' in script


# ---------------------------------------------------------------- nothing is left on the default


# The pages of the chosen workspace. The Workspaces page names its workspace itself.
PAGES = (
    "brief_page",
    "conversion_page",
    "dashboard",
    "events",
    "knowledge_page",
    "leads_page",
    "overview_page",
    "settings_page",
    "setup_page",
    "simulator",
    "template_drafts",
    "template_page",
    "workspaces_page",
)


def _defaulting() -> dict[tuple[str, str], int | None]:
    """The module functions whose `workspace_id` has a default, by module and name → its place
    among the arguments, or None when it is given by name only."""
    found: dict[tuple[str, str], int | None] = {}
    for path in SRC.rglob("*.py"):
        for node in ast.parse(path.read_text()).body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            args = [a.arg for a in node.args.args]
            first_default = len(args) - len(node.args.defaults)
            if "workspace_id" in args and args.index("workspace_id") >= first_default:
                found[path.stem, node.name] = args.index("workspace_id")
            for a, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
                if a.arg == "workspace_id" and default is not None:
                    found[path.stem, node.name] = None
    return found


def _called(call: ast.Call, imported: dict[str, tuple[str, str]], own: str) -> tuple[str, str]:
    """The module and name of what is called, as `_defaulting` has them."""
    if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
        module = call.func.value.id
        return imported.get(module, ("", module))[1], call.func.attr
    if isinstance(call.func, ast.Name):
        return imported.get(call.func.id, (own, call.func.id))
    return "", ""


def test_the_dashboard_says_whose_wherever_the_default_would_be_taken():
    defaulting = _defaulting()
    left, seen = [], 0
    for name in PAGES:
        tree = ast.parse((SRC / "web" / f"{name}.py").read_text())
        imported = {
            a.asname or a.name: ((node.module or "").rsplit(".", 1)[-1], a.name)
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for a in node.names
        }
        for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
            called = _called(call, imported, name)
            if called not in defaulting:
                continue
            seen += 1
            at = defaulting[called]
            # `**whose` (arg None) carries it too (settings_page).
            named = any(k.arg in ("workspace_id", None) for k in call.keywords)
            if not named and (at is None or len(call.args) <= at):
                left.append(f"{name}.py:{call.lineno} {'.'.join(called)}")
    assert left == []
    assert seen > 20  # the scan finds the calls


def test_the_dashboard_never_takes_the_defaults_own():
    """`deps.holder`, `.core`, `.resolved`, `.claude`... are the default workspace's."""
    own = {"holder", "core", "resolved", "claude", "drafter", "notifier", "templates_source"}
    left = []
    for name in PAGES:
        for node in ast.walk(ast.parse((SRC / "web" / f"{name}.py").read_text())):
            if isinstance(node, ast.Attribute) and node.attr in own:
                of = node.value
                if getattr(of, "attr", getattr(of, "id", None)) == "deps":
                    left.append(f"{name}.py:{node.lineno} deps.{node.attr}")
    assert left == []


def test_every_form_says_whose_page_it_is_on():
    # These name their workspace themselves, or are nobody's.
    elsewhere = re.compile(r'action="(/login|/logout|/workspace|/workspaces[^"]*)"')
    left = []
    for path in sorted(TEMPLATES.glob("*.html")):
        text = path.read_text()
        for form in re.finditer(r"<form\b[^>]*>.*?</form>", text, re.S):
            opening = form.group().split(">", 1)[0]
            if 'method="post"' not in opening or elsewhere.search(opening):
                continue
            if "workspace_field(request)" not in form.group():
                left.append(f"{path.name}: {opening}")
    assert left == []
