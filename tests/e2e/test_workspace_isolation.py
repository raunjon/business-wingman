"""Two businesses on one Wingman, from the first message to the ticket (BW-127).

The app is the one `wingman serve` builds, on a migrated database, for a host whose own business
(the default workspace) has a number, relay and events address too. Two workspaces are made over
the admin API: `acmeevents` with a Claude key of its own, `boltbakery` on the host's with a small
cap. Both live the same story at the same time, and their systems and Meta use the same ids for
their leads and messages, so anything looked up without its workspace would mix them up. Every
text a business writes or is sent carries its name, so a leak shows as the other's name.
"""

import base64
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from setup_world import PROPOSAL, response, tool_use
from sqlalchemy import select
from test_template_drafts_page import GOOD as TEMPLATE
from test_workspace_background import run_pass
from test_workspace_channels import (
    ADMIN_KEY,
    ENV_KEY,
    Net,
    Space,
    admin,
    deliver,
    delivery,
    make,
    rows,
    sender,
    signed_by,
)
from test_workspace_keys import BODIES, DOCUMENT, IDS, ROUTES, fill
from test_workspace_knowledge import write_folder
from world import EVENTCO, EVENTS_SETTINGS, PASSWORD, START, WHATSAPP_SETTINGS, Clock

from wingman_leads.assistant.claude import BUDGET_REASON
from wingman_leads.core.event_sender import waiting_workspaces
from wingman_leads.db.base import Base
from wingman_leads.db.migrate import upgrade_to_head
from wingman_leads.db.models import (
    ApiKey,
    ClaudeCall,
    Draft,
    Event,
    KnowledgeVersion,
    Lead,
    LeadConversion,
    Message,
    SetupProposal,
    TemplateDraft,
    TemplateSend,
)
from wingman_leads.knowledge.loader import load_templates
from wingman_leads.knowledge.models import Template
from wingman_leads.settings import Settings
from wingman_leads.web import app as app_module

ACME, BOLT = "acmeevents", "boltbakery"
HOST_KEY, ACME_KEY = "sk-ant-host-0001", "sk-ant-acme-0002"
# At the default model's list price a draft or an opening line costs $0.10; the setup run and the
# template draft well under a cent.
TOKENS = 1_000_000
EACH, CAP = 0.1, 0.25
RELAY_LEAD, WHATSAPP_LEAD = "919800000001", "919812345678"
# What the story leaves rows in, for each business.
WRITTEN = set(
    "leads messages drafts events lead_signals lead_interest lead_offerings lead_stages "
    "lead_outcomes lead_events lead_conversions lead_briefs template_sends knowledge_versions "
    "setup_proposals template_drafts api_keys api_calls claude_calls settings_changes "
    "workspace_settings".split()
)
# The columns that name a row of another table, with or without a foreign key.
REFERENCES = {
    "lead_id": "leads",
    "message_id": "messages",
    "covers_up_to_message_id": "messages",
    "opening_message_id": "messages",
    "resolved_up_to_message_id": "messages",
    "owner_seen_up_to_message_id": "messages",
    "draft_id": "drafts",
    "api_key_id": "api_keys",
}


class Claude:
    """`anthropic.Anthropic` on one key. It answers from the knowledge it is shown, so each answer
    names the business whose files were in the request, and keeps every request."""

    def __init__(self):
        self.requests: list[str] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request):
        asked = repr(request)
        self.requests.append(asked)
        shown = [s for s in (ACME, BOLT) if f"{s} Mixer" in asked]
        if not shown:
            # The setup agent starts with nothing and asks for the files itself.
            return response(tool_use("read_file", {"name": "offerings.yaml"}, "r1"))
        [slug] = shown
        tools = {t["name"] for t in request.get("tools", ())}
        if "record_draft" in tools:
            body = TEMPLATE["body"].replace("See you", f"{slug} hopes to see you")
            return response(tool_use("record_draft", TEMPLATE | {"body": body}, "t1"))
        if tools:
            return response(
                tool_use(
                    "record_proposal", PROPOSAL | {"summary": f"{slug} closes on a call."}, "p"
                )
            )
        draft = {
            "categories": ["price"],
            "reply": f"The {slug} Mixer is ₹1500.",
            "citations": [f"offering:{slug}1"],
            "confidence": "high",
            "needs_human": False,
            "needs_human_reason": "",
            "language": "en",
            "signals": [
                {"type": "asked_price", "strength": "clear", "kind": None, "quote": "How much"}
            ],
            "offering": f"{slug}1",
        }
        answer = response(
            SimpleNamespace(type="text", text=json.dumps(draft)), stop_reason="end_turn"
        )
        answer.usage.input_tokens, answer.usage.output_tokens = TOKENS, 0
        return answer


class Host:
    """The running Wingman, with the handles the shared helpers use."""

    def __init__(self, tmp_path):
        url = f"sqlite:///{tmp_path / 'wingman.db'}"
        upgrade_to_head(url)
        settings = Settings(
            _env_file=None,
            database_url=url,
            dashboard_password=PASSWORD,
            session_secret="test",
            anthropic_api_key=HOST_KEY,
            wingman_api_key=ENV_KEY,
            wingman_admin_key=ADMIN_KEY,
            wingman_secrets_key=base64.b64encode(b"k" * 32).decode(),
            public_base_url="https://wingman.example.com",
            ntfy_url="https://ntfy.example.com",
            ntfy_topic="host-topic",
            relay_send_url="https://host.example/send",
            relay_secret="h" * 40,
            knowledge_dir=EVENTCO,
            knowledge_root=tmp_path / "workspaces",
            offerings_saved_copy=tmp_path / "data" / "offerings.json",
            **WHATSAPP_SETTINGS,
            **EVENTS_SETTINGS,
        )
        deps = app_module.build_deps(settings)
        self.clock = deps.clock = Clock(START)
        self.factory, self.integration = deps.session_factory, deps.integration
        self.engine = self.factory.kw["bind"]
        self.client = TestClient(app_module.create_app(deps, start_worker=False))

    def close(self):
        self.client.app.state.deps.holders.stop()
        self.engine.dispose()


def answers(prefix: str):
    """A receiving server that numbers what it accepts, as every other one does: 1, 2, 3."""
    accepted = []

    def answer(request: httpx.Request) -> httpx.Response:
        accepted.append(request)
        return httpx.Response(200, json={"message_id": f"{prefix}-{len(accepted)}"})

    return answer


def on_meta(template: Template, footer: str) -> dict:
    """A template as the Graph API lists it, with the account's own footer."""

    def examples(part: str) -> list[str]:
        return [v.example for v in template.variables if v.part == part]

    components = [
        {"type": "BODY", "text": template.body, "example": {"body_text": [examples("body")]}},
        {"type": "FOOTER", "text": footer},
    ]
    if template.header:
        example = {"header_text": examples("header")}
        header = {"type": "HEADER", "format": "TEXT", "text": template.header, "example": example}
        components.append(header)
    buttons = [
        {"type": "QUICK_REPLY", "text": b.text}
        if b.url is None
        else {"type": "URL", "text": b.text, "url": b.url, "example": examples("button 1")}
        for b in template.buttons
    ]
    if buttons:
        components.append({"type": "BUTTONS", "buttons": buttons})
    return {
        "name": template.name,
        "language": template.language,
        "status": template.status.upper(),
        "category": template.category.upper(),
        "id": template.meta_id,
        "components": components,
    }


def graph():
    """Meta: a number's messages are `wamid.out-1`, `wamid.out-2`, ... on every number, and each
    business account has EventCo's templates, signed by the business."""
    accepted: dict[str, int] = {}
    templates = load_templates((EVENTCO / "templates.yaml").read_bytes())

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            [slug] = [
                s for s in (ACME, BOLT) if f"/{s}-account/message_templates" in str(request.url)
            ]
            return httpx.Response(200, json={"data": [on_meta(t, slug) for t in templates]})
        n = accepted[request.url.path] = accepted.get(request.url.path, 0) + 1
        return httpx.Response(200, json={"messages": [{"id": f"wamid.out-{n}"}]})

    return answer


def api(host, space: Space, method: str, path: str, expect: int = 200, **body) -> dict:
    answer = host.client.request(method, f"/api{path}", headers=space.key, json=body or None)
    assert answer.status_code == expect, (space.slug, method, path, answer.text)
    return answer.json()


def writes(host, space: Space, lead: str, n: int = 1) -> int:
    """A lead writes to the business's own system, which passes it in; its id in Wingman."""
    return api(
        host,
        space,
        "post",
        "/messages/inbound",
        external_lead_id=lead,
        external_message_id=f"{lead}-m{n}",
        kind="text",
        body=f"How much is the {space.slug} evening?",
        display_name=f"{space.slug} Ravi",
    )["lead_id"]


def writes_on_whatsapp(host, space: Space) -> int:
    """The same person writes to the business's number; the lead's id."""
    data = json.loads(delivery(space.number))
    value = data["entry"][0]["changes"][0]["value"]
    value["contacts"][0]["profile"]["name"] = f"{space.slug} Asha"
    value["messages"][0]["text"]["body"] = f"How much is the {space.slug} evening?"
    body = json.dumps(data).encode()
    assert deliver(host, space.hook, body, space.app_secret).status_code == 200
    [lead] = rows(host, Lead, Lead.workspace_id == space.id, Lead.channel == "whatsapp_cloud")
    return lead.id


def whatsapp_reports(host, space: Space, message_id: str, status: str) -> None:
    data = json.loads(delivery(space.number, "status"))
    for told in data["entry"][0]["changes"][0]["value"]["statuses"]:
        told |= {"id": message_id, "status": status}
    body = json.dumps(data).encode()
    assert deliver(host, space.hook, body, space.app_secret).status_code == 200


def approve_all(host, space: Space) -> None:
    for draft in api(host, space, "get", "/drafts")["drafts"]:
        api(host, space, "post", f"/drafts/{draft['id']}/send", decided_by=f"{space.slug} Mira")


def due(host) -> list[int]:
    with host.factory() as session:
        return waiting_workspaces(session, host.clock())


@pytest.fixture(scope="module")
def story(tmp_path_factory):
    """Both businesses' whole story, step by step side by side. The tests below only read it."""
    tmp_path = tmp_path_factory.mktemp("two")
    net, claudes = Net(), {HOST_KEY: Claude(), ACME_KEY: Claude()}
    net.does = {f"{slug}.example": answers("sent") for slug in (ACME, BOLT)}
    net.does["graph.facebook.com"] = graph()
    for slug in (ACME, BOLT):
        write_folder(tmp_path / "workspaces" / slug, slug)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(app_module, "httpx", SimpleNamespace(Client=net.client))
        patched.setattr(app_module, "make_claude", lambda key: claudes[key.get_secret_value()])
        host = Host(tmp_path)
        acme = make(host, ACME, anthropic_api_key=ACME_KEY)
        bolt = make(host, BOLT, host_key_monthly_cap_usd=CAP)
        two = (acme, bolt)

        # A lead on each channel writes, and each business's Claude drafts.
        relay = {s.slug: writes(host, s, RELAY_LEAD) for s in two}
        whatsapp = {s.slug: writes_on_whatsapp(host, s) for s in two}
        run_pass(host)
        # A person approves the drafts in the business's own system, and they arrive.
        for s in two:
            approve_all(host, s)
        for s in two:
            sent = "/messages/sent-1/status?by=external_id"
            api(host, s, "post", sent, status="delivered")
            whatsapp_reports(host, s, "wamid.out-1", "delivered")
        # The setup agent, a template draft and an opening line, while bolt has budget left.
        for s in two:
            api(host, s, "post", "/setup/runs", 202)
            host.client.app.state.setup_runners.of(s.id).join(timeout=30)
            api(host, s, "post", "/setup/template-drafts", 201, purpose="thank_you")
            api(host, s, "post", f"/leads/{relay[s.slug]}/brief/opening")
        # A call, then a payment, move the relay lead on to the ticket stage, and the business's
        # own system reports sending the ticket. Wingman sends the WhatsApp lead one. Either
        # converts its lead.
        for s in two:
            call = {"external_outcome_id": "call-1", "outcome": "converted"}
            call |= {"external_lead_id": RELAY_LEAD, "reason": f"{s.slug} yes"}
            api(host, s, "post", "/leads/outcomes", **call)
            paid = {"external_event_id": "pay-1", "event": "payment_received"}
            paid |= {"external_lead_id": RELAY_LEAD, "data": {"for": s.slug}}
            api(host, s, "post", "/leads/events", **paid, occurred_at=host.clock().isoformat())
        run_pass(host)
        for s in two:
            told = {"external_message_id": "ticket-1", "text": f"Your {s.slug} ticket"}
            told |= {"external_lead_id": RELAY_LEAD, "template": "ticket_confirmation"}
            api(host, s, "post", "/messages/outbound", **told)
            ticket = {"external_send_id": "ticket-2", "template": "ticket_confirmation"}
            ticket |= {"values": {"button 1 1": f"{s.slug}-T2"}}
            api(host, s, "post", "/leads/templates", lead_id=whatsapp[s.slug], **ticket)
        # One more lead each, known to that business only. Bolt has spent its budget.
        late = {s.slug: writes(host, s, f"only-{s.slug}") for s in two}
        run_pass(host)
        # The host raises bolt's cap, so what bolt is refused below is refused for what it asks.
        raised = {"settings": {"host_key_monthly_cap_usd": 100}}
        assert admin(host, "put", f"/{BOLT}/settings", json=raised).status_code == 200
        # Every event goes out.
        while waiting := due(host):
            for workspace_id in waiting:
                sender(host, net).deliver_due(
                    host.factory, now=host.clock(), workspace_id=workspace_id
                )
        yield SimpleNamespace(
            host=host,
            net=net,
            claudes=claudes,
            acme=acme,
            bolt=bolt,
            two=two,
            relay=relay,
            whatsapp=whatsapp,
            late=late,
        )
        host.close()


@pytest.fixture(params=[ACME, BOLT])
def pair(story, request) -> tuple[Space, Space]:
    """One business and the other, both ways round."""
    return story.two if request.param == ACME else story.two[::-1]


def table_rows(host, workspace_id: int) -> dict[str, list[dict]]:
    """Every row of the workspace, by table."""
    found = {}
    with host.engine.connect() as connection:
        for table in Base.metadata.sorted_tables:
            if "workspace_id" in table.c:
                query = select(table).where(table.c.workspace_id == workspace_id)
                if kept := [dict(r) for r in connection.execute(query).mappings()]:
                    found[table.name] = kept
    return found


# ---------------------------------------------------------------- the story itself


def test_each_lead_goes_from_its_first_message_to_a_ticket(story, pair):
    host, (space, _) = story.host, pair
    mine = {"relay": story.relay[space.slug], "whatsapp_cloud": story.whatsapp[space.slug]}

    leads = {lead.id: lead for lead in rows(host, Lead, Lead.workspace_id == space.id)}
    assert set(leads) == {*mine.values(), story.late[space.slug]}
    for channel, lead_id in mine.items():
        stage = "ticket" if channel == "relay" else "engaged"
        assert (leads[lead_id].channel, leads[lead_id].stage) == (channel, stage)
        [draft] = rows(host, Draft, Draft.lead_id == lead_id)
        assert (draft.status, draft.reply) == ("sent", f"The {space.slug} Mixer is ₹1500.")
        assert (draft.citations, draft.check_failures) == ([f"offering:{space.slug}1"], [])
        [reply] = rows(host, Message, Message.draft_id == draft.id)
        assert reply.delivery_status == "delivered"
    converted = rows(host, LeadConversion, LeadConversion.workspace_id == space.id)
    assert {(c.lead_id, c.how, c.offering_id) for c in converted} == {
        (mine["relay"], "reported", f"{space.slug}1"),
        (mine["whatsapp_cloud"], "sent", f"{space.slug}1"),
    }


# ---------------------------------------------------------------- where everything landed


def test_no_row_of_one_names_the_other_or_points_at_its_rows(story, pair):
    host, (space, other) = story.host, pair
    mine = table_rows(host, space.id)

    assert WRITTEN <= set(mine), "the story wrote to every table this is about"
    ids = {table: {row["id"] for row in kept if "id" in row} for table, kept in mine.items()}
    for table, kept in mine.items():
        for row in kept:
            assert other.slug not in str(row).lower(), (table, row)
            for column, target in REFERENCES.items():
                if row.get(column) is not None:
                    assert row[column] in ids[target], (table, column, row)


def test_nothing_landed_in_the_hosts_own_workspace(story):
    """Only what it had at its start: its knowledge and the key from `.env`."""
    assert set(table_rows(story.host, 1)) <= {"knowledge_versions", "api_keys"}
    everyone = {1, story.acme.id, story.bolt.id}
    with story.host.engine.connect() as connection:
        for table in Base.metadata.sorted_tables:
            if "workspace_id" in table.c:
                found = set(connection.scalars(select(table.c.workspace_id)))
                assert found <= everyone, table.name


def test_every_reply_went_through_the_businesss_own_relay_or_number(story, pair):
    net, (space, other) = story.net, pair
    [relayed] = net.to(f"//{space.slug}.example/send")
    assert signed_by(relayed, space.relay_secret) and not signed_by(relayed, other.relay_secret)
    relayed = json.loads(relayed.content)
    assert relayed["text"] == f"The {space.slug} Mixer is ₹1500."
    assert relayed["lead"] == {
        "external_id": RELAY_LEAD,
        "wingman_id": story.relay[space.slug],
    }

    reply, ticket = net.to(f"/{space.number}/messages")
    for request in (reply, ticket):
        assert request.headers["Authorization"] == f"Bearer {space.slug}-token"
        assert other.slug not in request.content.decode()
    assert json.loads(ticket.content)["template"]["name"] == "ticket_confirmation"


def test_the_templates_read_from_whatsapp_are_the_accounts_own(story, pair):
    """The setup run read them, into the business's own knowledge."""
    space, _ = pair
    knowledge = story.host.client.app.state.deps.knowledge_for(space.id)
    assert knowledge.templates and {t.footer for t in knowledge.templates} == {space.slug}


def test_every_event_went_to_the_businesss_own_address(story, pair):
    host, net, (space, other) = story.host, story.net, pair
    posted = net.to(f"//{space.slug}.example/events")

    stored = rows(host, Event, Event.workspace_id == space.id)
    assert {e.status for e in stored} == {"delivered"}
    assert sorted(r.headers["X-Wingman-Event-Id"] for r in posted) == sorted(
        e.event_id for e in stored
    )
    for request in posted:
        assert signed_by(request, space.events_secret)
        assert not signed_by(request, other.events_secret)
        assert other.slug not in request.content.decode().lower()
        if (lead := json.loads(request.content)["lead"]) is not None:
            [row] = rows(host, Lead, Lead.id == lead["id"])
            assert row.workspace_id == space.id
    types = {r.headers["X-Wingman-Event"] for r in posted}
    assert types >= {
        "lead.created",
        "message.received",
        "draft.needs_approval",
        "draft.decided",
        "message.sent",
        "message.status_changed",
        "lead.insight",
        "lead.stage_changed",
        "lead.outcome_recorded",
        "lead.converted",
        "setup.proposal_ready",
    }
    assert ("workspace.budget_reached" in types) == (space is story.bolt)


def test_nothing_was_sent_anywhere_else(story):
    """Every request is to one of the two, or an alert to the host's topic with its business's
    name: the host's own relay, events address and number got nothing."""
    for request in story.net.requests:
        url = request.url
        if url.host == "ntfy.example.com":
            assert url.path == "/host-topic"
            names = [s.slug for s in story.two if f"[{s.slug.title()}]" in request.headers["Title"]]
            assert len(names) == 1
        elif url.host == "graph.facebook.com":
            [space] = [s for s in story.two if f"/{s.slug}-" in url.path]
            assert url.path.endswith((f"/{space.number}/messages", "/message_templates")), url
            assert request.headers["Authorization"] == f"Bearer {space.slug}-token"
        else:
            assert url.host in {f"{s.slug}.example" for s in story.two}, url


# ---------------------------------------------------------------- Claude


def test_each_key_was_asked_only_about_its_own_business(story):
    own, hosts = story.claudes[ACME_KEY].requests, story.claudes[HOST_KEY].requests
    assert own and hosts
    assert not any(BOLT in asked for asked in own)
    assert not any(ACME in asked for asked in hosts)


def test_every_call_is_paid_for_by_the_right_key(story):
    host = story.host
    kinds = {}
    for space, payer, drafts in ((story.acme, "own", 3), (story.bolt, "host", 2)):
        calls = rows(host, ClaudeCall, ClaudeCall.workspace_id == space.id)
        assert {c.paid_by for c in calls} == {payer}
        kinds[space.slug] = {c.kind for c in calls}
        assert len([c for c in calls if c.kind == "draft"]) == drafts
        asked = story.claudes[ACME_KEY if payer == "own" else HOST_KEY].requests
        assert len(calls) == len(asked)
        usage = api(host, space, "get", "/usage")
        assert usage["claude_calls"] == len(calls)
        assert usage["paid_by"][payer]["claude_calls"] == len(calls)
        assert usage["cost_usd"] == pytest.approx((drafts + 1) * EACH, abs=0.05)
    assert kinds[ACME] == kinds[BOLT] and len(kinds[ACME]) == 4
    assert rows(host, ClaudeCall, ClaudeCall.workspace_id == 1) == []

    month = host.client.get(
        "/api/admin/usage", headers={"Authorization": f"Bearer {ADMIN_KEY}"}
    ).json()
    spent = {
        w["slug"]: (w["own"]["claude_calls"], w["host"]["claude_calls"])
        for w in month["workspaces"]
    }
    assert spent["default"] == (0, 0)
    assert spent[ACME][0] > 0 and spent[ACME][1] == 0
    assert spent[BOLT][0] == 0 and spent[BOLT][1] > 0


def test_the_cap_stops_only_the_business_that_reached_it(story):
    host = story.host
    [acme] = rows(host, Draft, Draft.lead_id == story.late[ACME])
    [bolt] = rows(host, Draft, Draft.lead_id == story.late[BOLT])
    assert acme.error is None and acme.reply == f"The {ACME} Mixer is ₹1500."
    assert (bolt.error, bolt.needs_human_reason) == ("budget_reached", BUDGET_REASON)
    assert not bolt.reply


# ---------------------------------------------------------------- the API


def ids_of(story, space: Space) -> dict[str, int]:
    """A row of the business's for each kind of id an API path takes."""
    host, lead_id = story.host, story.relay[space.slug]

    def first(model, *where) -> int:
        return rows(host, model, model.workspace_id == space.id, *where)[0].id

    return {
        "lead": lead_id,
        "reply": first(Message, Message.direction == "out"),
        "draft": first(Draft),
        "event": first(Event),
        "version": first(KnowledgeVersion),
        "proposal": first(SetupProposal),
        "template_draft": first(TemplateDraft),
        "template_send": first(TemplateSend),
    }


BY_ID = [(m, p) for m, p in ROUTES if any(pattern in p for pattern in IDS)]


@pytest.mark.parametrize(("method", "path"), BY_ID, ids=lambda v: v)
def test_every_path_with_the_others_ids_is_not_found(story, pair, method, path):
    host, (space, other) = story.host, pair
    before = table_rows(host, other.id)
    content = DOCUMENT["paths"][path][method].get("requestBody", {}).get("content", {})
    body = BODIES.get((method, path)) or content.get("application/json", {}).get("example")

    answer = host.client.request(
        method, fill(path, ids_of(story, other)), headers=space.key, json=body
    )

    assert answer.status_code == 404, answer.text
    assert other.slug not in answer.text.lower()
    assert table_rows(host, other.id) == before


def test_the_others_leads_are_not_found_by_what_a_body_or_query_names(story, pair):
    host, (space, other) = story.host, pair
    before = table_rows(host, other.id)
    theirs, external = story.late[other.slug], f"only-{other.slug}"
    calls = [
        ("get", f"/leads/{external}?by=external_id", None),
        ("get", f"/leads/{external}/messages?by=external_id", None),
        ("post", "/leads/conversions", {"lead_id": theirs}),
        ("post", "/leads/conversions", {"external_lead_id": external}),
        (
            "post",
            "/leads/templates",
            {"lead_id": theirs, "external_send_id": "s-1", "template": "event_welcome"},
        ),
        (
            "post",
            "/leads/events",
            {
                "external_lead_id": external,
                "external_event_id": "e-1",
                "event": "payment_received",
                "occurred_at": START.isoformat(),
            },
        ),
        (
            "post",
            "/leads/outcomes",
            {"external_lead_id": external, "external_outcome_id": "o-1", "outcome": "maybe"},
        ),
    ]
    for method, path, body in calls:
        answer = host.client.request(method, f"/api{path}", headers=space.key, json=body)
        assert answer.status_code == 404, (path, answer.text)
    assert table_rows(host, other.id) == before


LISTS = [path for method, path in ROUTES if method == "get" and "{" not in path]


@pytest.mark.parametrize("path", LISTS)
def test_no_list_or_number_shows_the_other(story, pair, path):
    host, (space, other) = story.host, pair
    answer = host.client.get(path, headers=space.key)
    assert answer.status_code in (200, 404, 409), answer.text
    assert other.slug not in answer.text.lower()


def test_the_same_ids_are_each_businesss_own_lead(story, pair):
    host, (space, _) = story.host, pair
    for lead, name in ((RELAY_LEAD, "Ravi"), (WHATSAPP_LEAD, "Asha")):
        seen = api(host, space, "get", f"/leads/{lead}?by=external_id")
        assert seen["display_name"] == f"{space.slug} {name}"
    assert api(host, space, "get", "/leads")["total"] == 3


def test_the_keys_are_each_businesss_own(story):
    keys = rows(story.host, ApiKey)
    assert sorted(k.workspace_id for k in keys) == [1, story.acme.id, story.bolt.id]
