"""Each workspace sends and receives through its own channels (BW-123): two workspaces made over
the admin API, each with its number, relay, events address and alerts, beside the default one.
What goes out is recorded by address, so a test sees whose endpoint got it and whose secret
signed it."""

import base64
import hashlib
import hmac
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from test_webhook import payload
from world import (
    REPLY,
    WHATSAPP_APP_SECRET,
    WHATSAPP_PHONE_NUMBER_ID,
    WHATSAPP_VERIFY_TOKEN,
    World,
    result,
)

from wingman_leads.assistant.drafter import FakeDrafter
from wingman_leads.channels.base import ChannelError
from wingman_leads.channels.relay import verify_signature
from wingman_leads.core import actions, events
from wingman_leads.core.event_sender import EventSender, EventThread
from wingman_leads.core.settings_changes import Who
from wingman_leads.core.worker import WorkerThread, process_due
from wingman_leads.db.models import (
    CategorySetting,
    DeliveryReport,
    Draft,
    Event,
    Lead,
    Message,
    StageSetting,
    TemplateSend,
    Workspace,
)
from wingman_leads.web import app as app_module

ADMIN_KEY = "admin_test_0123456789abcdef0123456789abcdef"
ENV_KEY = "wk_test_0123456789abcdef0123456789abcdef"
HOOK = "/webhooks/whatsapp"
HOST_TOPIC = "host-topic"


@dataclass
class Space:
    """A workspace as its system and Meta know it."""

    id: int
    slug: str
    key: dict
    hook: str

    @property
    def number(self) -> str:
        return f"{self.slug}-number"

    @property
    def app_secret(self) -> str:
        return f"{self.slug}-app-secret"

    @property
    def relay_secret(self) -> str:
        return f"{self.slug}-relay-secret-".ljust(40, "r")

    @property
    def events_secret(self) -> str:
        return f"{self.slug}-events-secret-".ljust(40, "e")


@dataclass
class Net:
    """Everything the app sends out; nothing leaves the test."""

    requests: list[httpx.Request] = field(default_factory=list)
    # What a host does instead of answering 200.
    does: dict[str, object] = field(default_factory=dict)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host in self.does:
            return self.does[request.url.host](request)
        if request.url.host == "graph.facebook.com":
            if request.method == "GET":
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"messages": [{"id": f"wamid.{len(self.requests)}"}]})
        return httpx.Response(200, json={"message_id": f"r-{len(self.requests)}"})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))

    def to(self, part: str) -> list[httpx.Request]:
        return [r for r in self.requests if part in str(r.url)]


@pytest.fixture
def net(monkeypatch) -> Net:
    net = Net()
    monkeypatch.setattr(app_module, "httpx", SimpleNamespace(Client=net.client))
    return net


@pytest.fixture
def world(tmp_path, net):
    w = World(
        tmp_path,
        api_key=ENV_KEY,
        whatsapp=True,
        events=True,
        settings={
            "wingman_admin_key": ADMIN_KEY,
            "wingman_secrets_key": base64.b64encode(b"k" * 32).decode(),
            "ntfy_url": "https://ntfy.example.com",
            "ntfy_topic": HOST_TOPIC,
            "public_base_url": "https://wingman.example.com",
        },
    )
    with w.factory() as session:
        session.add(Workspace(id=1, slug="default", name="Default", status="active"))
        session.commit()
    yield w
    w.engine.dispose()


def admin(world: World, method: str, path: str = "", **kwargs) -> httpx.Response:
    headers = {"Authorization": f"Bearer {ADMIN_KEY}"}
    return world.client.request(method, f"/api/admin/workspaces{path}", headers=headers, **kwargs)


def make(world: World, slug: str, *, whatsapp=True, relay=True, events=True, **more) -> Space:
    space = Space(0, slug, {}, "")
    settings = dict(more)
    if whatsapp:
        settings |= {
            "whatsapp_access_token": f"{slug}-token",
            "whatsapp_phone_number_id": space.number,
            "whatsapp_app_secret": space.app_secret,
            "whatsapp_verify_token": f"{slug}-verify",
            "whatsapp_business_account_id": f"{slug}-account",
        }
    if relay:
        settings |= {
            "relay_send_url": f"https://{slug}.example/send",
            "relay_secret": space.relay_secret,
        }
    if events:
        settings |= {
            "events_url": f"https://{slug}.example/events",
            "events_secret": space.events_secret,
        }
    made = admin(world, "post", json={"slug": slug, "name": slug.title(), "settings": settings})
    assert made.status_code == 201, made.text
    made = made.json()
    with world.factory() as session:
        space.id = session.scalars(select(Workspace.id).where(Workspace.slug == slug)).one()
        # Told of its own making, which the tests below leave out of what they count.
        made_event = session.scalars(select(Event).where(Event.workspace_id == space.id)).all()
        assert {e.type for e in made_event} <= {"settings.changed"}
        for event in made_event:
            session.delete(event)
        session.commit()
    space.key = {"Authorization": f"Bearer {made['key']['secret']}"}
    space.hook = made["whatsapp_webhook_url"].removeprefix("https://wingman.example.com")
    return space


@pytest.fixture
def two(world) -> tuple[Space, Space]:
    return make(world, "acme"), make(world, "bolt")


def deps(world: World):
    return world.client.app.state.deps


def delivery(number: str, name: str = "text") -> bytes:
    """A recorded delivery, for the phone number with this id."""
    data = payload(name)
    for entry in data["entry"]:
        for change in entry["changes"]:
            change["value"]["metadata"]["phone_number_id"] = number
    return json.dumps(data).encode()


def deliver(world: World, path: str, body: bytes, secret: str) -> httpx.Response:
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return world.client.post(path, content=body, headers={"X-Hub-Signature-256": signature})


def rows(world: World, model, *where) -> list:
    with world.factory() as session:
        return list(session.scalars(select(model).where(*where).order_by(model.id)))


def owners(world: World, model) -> set[int]:
    return {row.workspace_id for row in rows(world, model)}


def write_in(world: World, space: Space, lead: str = "lead-1", n: int = 1) -> int:
    """A lead of the workspace's own system writes; its id in Wingman."""
    stored = world.client.post(
        "/api/messages/inbound",
        headers=space.key,
        json={
            "external_lead_id": lead,
            "external_message_id": f"{lead}-m{n}",
            "kind": "text",
            "body": "How much is the Saturday mixer?",
            "display_name": "Ravi",
        },
    )
    assert stored.status_code == 200, stored.text
    return stored.json()["lead_id"]


def draft_for(world: World, space: Space) -> list[int]:
    """A worker pass over the workspace, past the debounce."""
    world.clock.at += timedelta(seconds=60)
    d = deps(world)
    with world.factory() as session:
        return process_due(
            session,
            now=world.clock(),
            knowledge=world.holder.current,
            drafter=FakeDrafter([result()]),
            core=d.core_for(space.id),
            notifier=d.notifier_for(space.id),
            base_url="https://wingman.example.com",
            clock=world.clock,
        )


def signed_by(request: httpx.Request, secret: str) -> bool:
    return verify_signature(
        secret,
        request.content,
        request.headers["X-Wingman-Timestamp"],
        request.headers["X-Wingman-Signature-256"],
    )


# ---------------------------------------------------------------- the webhook


def test_a_message_on_a_workspaces_path_makes_only_its_lead(world, two):
    acme, bolt = two

    response = deliver(world, bolt.hook, delivery(bolt.number), bolt.app_secret)

    assert response.status_code == 200
    [lead] = rows(world, Lead)
    assert (lead.workspace_id, lead.channel) == (bolt.id, "whatsapp_cloud")
    assert owners(world, Message) == {bolt.id}
    assert owners(world, Event) == {bolt.id}


def test_the_same_number_writing_to_two_workspaces_is_two_leads(world, two):
    for space in two:
        body = delivery(space.number)
        assert deliver(world, space.hook, body, space.app_secret).status_code == 200
    body = delivery(WHATSAPP_PHONE_NUMBER_ID)
    assert deliver(world, HOOK, body, WHATSAPP_APP_SECRET).status_code == 200

    leads = rows(world, Lead)
    assert {lead.workspace_id for lead in leads} == {1, two[0].id, two[1].id}
    assert len({lead.external_id for lead in leads}) == 1


def test_a_delivery_for_another_workspaces_number_is_refused_and_logged(world, two, caplog):
    acme, bolt = two

    with caplog.at_level(logging.WARNING):
        response = deliver(world, acme.hook, delivery(bolt.number), acme.app_secret)

    assert response.status_code == 403
    assert rows(world, Lead) == [] and rows(world, Message) == []
    assert f"isn't workspace {acme.id}'s" in caplog.text
    assert "919812345678" not in caplog.text and "Saturday" not in caplog.text
    assert acme.hook.rsplit("/", 1)[1] not in caplog.text


def test_in_a_mixed_delivery_only_the_workspaces_own_is_stored(world, two):
    acme, bolt = two
    ours, theirs = (json.loads(delivery(s.number)) for s in (acme, bolt))
    theirs["entry"][0]["changes"][0]["value"]["messages"][0]["id"] = "wamid.theirs"
    ours["entry"] += theirs["entry"]

    response = deliver(world, acme.hook, json.dumps(ours).encode(), acme.app_secret)

    assert response.status_code == 200
    [message] = rows(world, Message)
    assert message.workspace_id == acme.id and message.external_id != "wamid.theirs"


def test_another_workspaces_app_secret_is_401(world, two):
    acme, bolt = two

    for secret in (acme.app_secret, WHATSAPP_APP_SECRET):
        assert deliver(world, bolt.hook, delivery(bolt.number), secret).status_code == 401
    assert world.client.post(bolt.hook, content=delivery(bolt.number)).status_code == 401
    assert rows(world, Message) == []


def test_the_handshake_takes_only_the_paths_own_verify_token(world, two):
    acme, bolt = two

    def ask(path, token):
        params = {"hub.mode": "subscribe", "hub.verify_token": token, "hub.challenge": "42"}
        return world.client.get(path, params=params)

    assert ask(acme.hook, "acme-verify").text == "42"
    assert ask(HOOK, WHATSAPP_VERIFY_TOKEN).text == "42"
    for path, token in ((bolt.hook, "acme-verify"), (acme.hook, WHATSAPP_VERIFY_TOKEN)):
        assert ask(path, token).status_code == 403
    assert ask(HOOK, "acme-verify").status_code == 403


def test_an_unknown_token_or_no_number_is_404(world):
    bare = make(world, "bare", whatsapp=False)

    for path in (HOOK + "/not-a-token", bare.hook):
        assert deliver(world, path, delivery("x"), "x").status_code == 404
        assert world.client.get(path).status_code == 404
    assert set(deps(world).core_for(bare.id).channels) == {"simulator", "relay"}


def test_a_suspended_workspaces_deliveries_are_dropped(world, two, caplog):
    acme, bolt = two
    body = delivery(bolt.number)
    assert admin(world, "post", "/bolt/suspend").status_code == 200

    with caplog.at_level(logging.WARNING):
        assert deliver(world, bolt.hook, body, bolt.app_secret).status_code == 200
    assert "suspended" in caplog.text
    assert deliver(world, bolt.hook, body, "wrong").status_code == 401
    assert rows(world, Lead) == []

    admin(world, "post", "/bolt/resume")
    assert deliver(world, bolt.hook, body, bolt.app_secret).status_code == 200
    assert owners(world, Lead) == {bolt.id}


def test_the_default_workspaces_path_is_as_it_was_and_its_token_works_too(world):
    def default_hook():
        with world.factory() as session:
            return f"{HOOK}/{session.get(Workspace, 1).webhook_token}"

    seen = admin(world, "get", "/default").json()
    assert seen["whatsapp_webhook_url"] == f"https://wingman.example.com{HOOK}"
    # The old path ignores another number's delivery with a 200, and refuses with a 403.
    assert deliver(world, HOOK, delivery("other"), WHATSAPP_APP_SECRET).status_code == 200
    assert deliver(world, HOOK, delivery("other"), "wrong").status_code == 403
    assert rows(world, Lead) == []
    body = delivery(WHATSAPP_PHONE_NUMBER_ID)
    assert deliver(world, default_hook(), body, WHATSAPP_APP_SECRET).status_code == 200
    assert deliver(world, HOOK, body, WHATSAPP_APP_SECRET).status_code == 200
    assert [lead.workspace_id for lead in rows(world, Lead)] == [1]
    assert len(rows(world, Message)) == 1


def test_every_workspace_has_its_own_random_path(world, two):
    acme, bolt = two
    tokens = {space.hook.removeprefix(HOOK + "/") for space in two}
    assert len(tokens) == 2 and all(len(token) >= 40 for token in tokens)
    assert admin(world, "get", "/acme").json()["whatsapp_webhook_url"].endswith(acme.hook)


# ---------------------------------------------------------------- replies


def test_a_draft_approved_in_a_workspace_goes_to_its_relay(world, net, two):
    acme, bolt = two
    write_in(world, bolt)
    write_in(world, acme)
    [draft_id] = draft_for(world, acme)

    refused = world.client.post(
        f"/api/drafts/{draft_id}/send", headers=bolt.key, json={"decided_by": "Mira"}
    )
    sent = world.client.post(
        f"/api/drafts/{draft_id}/send", headers=acme.key, json={"decided_by": "Mira"}
    )

    assert refused.status_code == 404
    assert sent.status_code == 200, sent.text
    [request] = net.to(".example/send")
    assert str(request.url) == "https://acme.example/send"
    assert json.loads(request.content)["text"] == REPLY
    assert signed_by(request, acme.relay_secret) and not signed_by(request, bolt.relay_secret)
    [reply] = rows(world, Message, Message.direction == "out")
    assert reply.workspace_id == acme.id
    assert [(d.workspace_id, d.status) for d in rows(world, Draft)] == [(acme.id, "sent")]


def test_a_reply_goes_out_through_the_workspaces_own_number(world, net, two):
    acme, bolt = two
    for space in two:
        deliver(world, space.hook, delivery(space.number), space.app_secret)
    [lead] = rows(world, Lead, Lead.workspace_id == bolt.id)

    sent = world.client.post(
        f"/api/leads/{lead.id}/reply",
        headers=bolt.key,
        json={"decided_by": "Mira", "text": "It's ₹1500."},
    )

    assert sent.status_code == 200, sent.text
    [request] = net.requests
    assert f"/{bolt.number}/messages" in str(request.url)
    assert request.headers["Authorization"] == "Bearer bolt-token"
    [reply] = rows(world, Message, Message.direction == "out")
    assert (reply.workspace_id, reply.lead_id) == (bolt.id, lead.id)
    assert world.channel.sent == []


def test_the_workers_own_sends_are_the_workspaces(world, net, two):
    acme, bolt = two
    # A plain session: these rows are arranged, not something that happened.
    with sessionmaker(world.engine)() as session:
        for space in two:
            session.add(CategorySetting(workspace_id=space.id, category_id="price", mode="auto"))
        session.commit()
    write_in(world, acme)
    write_in(world, bolt)

    [draft_id] = draft_for(world, bolt)

    assert [str(r.url) for r in net.requests] == ["https://bolt.example/send"]
    [draft] = rows(world, Draft)
    assert (draft.id, draft.workspace_id, draft.status) == (draft_id, bolt.id, "auto_sent")
    assert {m.workspace_id for m in rows(world, Message, Message.direction == "out")} == {bolt.id}
    [waiting] = rows(world, Lead, Lead.draft_due_at.is_not(None))
    assert waiting.workspace_id == acme.id


def test_an_automatic_template_goes_out_through_the_workspaces_own_number(world, net, two):
    acme, bolt = two
    for space in two:
        deliver(world, space.hook, delivery(space.number), space.app_secret)
    k = world.holder.current
    stage = next(s for s in k.path.stages if s.template == "event_welcome")
    with sessionmaker(world.engine)() as session:
        for space in two:
            session.add(StageSetting(workspace_id=space.id, stage_id=stage.id, mode="auto"))
        session.commit()

    draft_for(world, bolt)

    sends = rows(world, TemplateSend)
    assert [(s.workspace_id, s.template, s.status) for s in sends] == [
        (bolt.id, "event_welcome", "auto_sent")
    ]
    [request] = net.to("/messages")
    assert f"/{bolt.number}/messages" in str(request.url)
    assert json.loads(request.content)["template"]["name"] == "event_welcome"
    [sent] = rows(world, Message, Message.direction == "out")
    assert sent.workspace_id == bolt.id


def test_another_workspaces_lead_cant_be_sent_to(world, net, two):
    acme, bolt = two
    lead_id = write_in(world, bolt)

    for core in (deps(world).core_for(1), deps(world).core_for(acme.id)):
        with world.factory() as session, pytest.raises(LookupError):
            actions.reply_myself(
                session, lead_id, "Hello", core=core, now=world.clock(), decided_by="Mira"
            )
    assert net.requests == [] and world.channel.sent == []


def test_without_a_relay_a_reply_is_refused(world, net):
    bare = make(world, "bare", relay=False)
    make(world, "acme")
    lead_id = write_in(world, bare)

    refused = world.client.post(
        f"/api/leads/{lead_id}/reply",
        headers=bare.key,
        json={"decided_by": "Mira", "text": "Hello"},
    )

    assert refused.status_code == 502
    assert net.requests == []
    assert rows(world, Message, Message.direction == "out") == []


def test_new_settings_are_used_by_the_next_send(world, net, two):
    acme, bolt = two
    deliver(world, acme.hook, delivery(acme.number), acme.app_secret)
    [lead] = rows(world, Lead)
    before, others = deps(world).core_for(acme.id), deps(world).core_for(bolt.id)
    changed = {"whatsapp_phone_number_id": "new-number", "whatsapp_access_token": "new-token"}

    assert admin(world, "put", "/acme/settings", json={"settings": changed}).status_code == 200
    world.client.post(
        f"/api/leads/{lead.id}/reply",
        headers=acme.key,
        json={"decided_by": "Mira", "text": "Hello"},
    )

    [request] = net.requests
    assert "/new-number/messages" in str(request.url)
    assert request.headers["Authorization"] == "Bearer new-token"
    assert deps(world).core_for(acme.id) is not before
    assert deps(world).core_for(bolt.id) is others
    none = dict.fromkeys(n for n in deps(world).resolved_for(1).__class__.model_fields)
    none = {n: None for n in none if n.startswith("whatsapp_")}
    admin(world, "put", "/acme/settings", json={"settings": none})
    assert "whatsapp_cloud" not in deps(world).core_for(acme.id).channels
    assert deliver(world, acme.hook, delivery("new-number"), acme.app_secret).status_code == 404


# ---------------------------------------------------------------- how far a reply got, and alerts


def fail(world: World, space: Space) -> int:
    """A reply of the workspace's, reported as failed by its system; the lead's id."""
    lead_id = write_in(world, space)
    world.client.post(
        f"/api/leads/{lead_id}/reply",
        headers=space.key,
        json={"decided_by": "Mira", "text": "Hello"},
    )
    [reply] = rows(world, Message, Message.lead_id == lead_id, Message.direction == "out")
    failed = world.client.post(
        f"/api/messages/{reply.id}/status", headers=space.key, json={"status": "failed"}
    )
    assert failed.status_code == 200, failed.text
    assert failed.json()["delivery_status"] == "failed"
    return lead_id


def test_alerts_go_to_the_workspaces_topic_or_the_hosts_with_its_name(world, net):
    own = make(world, "acme", ntfy_topic="acme-topic")
    shared = make(world, "bolt")

    fail(world, own)
    [alert] = net.to("ntfy.example.com")
    assert alert.url.path == "/acme-topic" and "[" not in alert.headers["Title"]

    fail(world, shared)
    [_, alert] = net.to("ntfy.example.com")
    assert alert.url.path == f"/{HOST_TOPIC}"
    assert alert.headers["Title"].startswith("[Bolt] ")
    assert world.notifier.sent == []


def test_a_failed_reply_is_the_workspaces_to_answer_again(world, two):
    acme, bolt = two
    lead_id = fail(world, bolt)

    [draft] = rows(world, Draft)
    assert (draft.workspace_id, draft.lead_id, draft.status) == (bolt.id, lead_id, "pending")


def test_a_status_report_moves_only_the_workspaces_own_message(world, two):
    """Both numbers' messages can have the same id: each path moves its own."""
    acme, bolt = two
    ids = {}
    for space in two:
        deliver(world, space.hook, delivery(space.number), space.app_secret)
    with sessionmaker(world.engine)() as session:
        for lead in session.scalars(select(Lead)).all():
            message = Message(
                workspace_id=lead.workspace_id,
                lead_id=lead.id,
                channel="whatsapp_cloud",
                external_id="wamid.same",
                direction="out",
                kind="text",
                body="Hello",
                sender="owner",
                delivery_status="sent",
                created_at=world.clock(),
            )
            session.add(message)
            session.flush()
            ids[lead.workspace_id] = message.id
        session.commit()
    data = json.loads(delivery(bolt.number, "status"))
    for change in data["entry"][0]["changes"]:
        for status in change["value"]["statuses"]:
            status |= {"id": "wamid.same", "status": "delivered"}

    response = deliver(world, bolt.hook, json.dumps(data).encode(), bolt.app_secret)

    assert response.status_code == 200
    now = {m.workspace_id: m.delivery_status for m in rows(world, Message) if m.id in ids.values()}
    assert now == {acme.id: "sent", bolt.id: "delivered"}


def early_failure(world: World, space: Space) -> int:
    """The workspace's system reports a message failed, then records the message; its lead."""
    early = world.client.post(
        "/api/messages/early/status?by=external_id", headers=space.key, json={"status": "failed"}
    )
    assert early.status_code == 200 and early.json()["message_id"] is None, early.text
    stored = world.client.post(
        "/api/messages/outbound",
        headers=space.key,
        json={"external_lead_id": "lead-1", "external_message_id": "early", "text": "Hello"},
    )
    assert stored.status_code == 200, stored.text
    return stored.json()["lead_id"]


def test_the_worker_applies_every_workspaces_early_reports(world, net, two):
    """A report that beat its message is applied once the message is stored, with no knowledge."""
    leads = {space.id: early_failure(world, space) for space in two}

    WorkerThread(deps(world), interval=1).run_once(now=world.clock())

    sent = rows(world, Message, Message.direction == "out")
    assert {(m.workspace_id, m.delivery_status) for m in sent} == {(i, "failed") for i in leads}
    assert rows(world, DeliveryReport) == []
    drafts = rows(world, Draft, Draft.status == "pending")
    assert {d.workspace_id: d.lead_id for d in drafts} == leads
    titles = sorted(a.headers["Title"].split("]")[0] for a in net.to("ntfy.example.com"))
    assert titles == ["[Acme", "[Bolt"]


def test_one_workspaces_trouble_or_suspension_leaves_the_others_reports_applied(
    world, two, monkeypatch, caplog
):
    acme, bolt = two
    third = make(world, "cove")
    for space in (acme, bolt, third):
        early_failure(world, space)
    assert admin(world, "post", "/bolt/suspend").status_code == 200
    d = deps(world)
    real = d.notifier_for

    def broken(workspace_id):
        if workspace_id == acme.id:
            raise RuntimeError("a-secret")
        return real(workspace_id)

    monkeypatch.setattr(d, "notifier_for", broken)
    WorkerThread(d, interval=1).run_once(now=world.clock())

    assert owners(world, DeliveryReport) == {acme.id, bolt.id}
    assert "a-secret" not in caplog.text
    monkeypatch.undo()
    admin(world, "post", "/bolt/resume")
    WorkerThread(d, interval=1).run_once(now=world.clock() + timedelta(hours=2))
    assert rows(world, DeliveryReport) == []
    sent = rows(world, Message, Message.direction == "out")
    assert {m.delivery_status for m in sent} == {"failed"}


# ---------------------------------------------------------------- events


def sender(world: World, net: Net) -> EventSender:
    return EventSender(client=net.client(), target=world.integration.events)


def types_to(net: Net, slug: str) -> list[str]:
    return [r.headers["X-Wingman-Event"] for r in net.to(f"{slug}.example/events")]


def test_events_go_to_their_workspaces_address_signed_with_its_secret(world, net, two):
    acme, bolt = two
    write_in(world, acme)
    write_in(world, bolt)
    write_in(world, bolt, n=2)

    for space in two:
        sender(world, net).deliver_due(world.factory, now=world.clock(), workspace_id=space.id)

    assert types_to(net, "acme") == ["lead.created", "message.received"]
    assert types_to(net, "bolt") == ["lead.created", "message.received", "message.received"]
    for space in two:
        for request in net.to(f"{space.slug}.example/events"):
            assert signed_by(request, space.events_secret)
    assert len(net.requests) == 5
    assert {e.status for e in rows(world, Event)} == {"delivered"}


def test_a_workspace_without_an_address_writes_no_events(world):
    """The default workspace having one changes nothing for it."""
    quiet = make(world, "quiet", events=False)
    write_in(world, quiet)
    assert rows(world, Event) == []


def test_a_workspaces_events_are_its_to_list_and_retry(world, two):
    acme, bolt = two
    for space in two:
        write_in(world, space)
    with sessionmaker(world.engine)() as session:
        for event in session.scalars(select(Event)):
            event.status = "dead"
        session.commit()
    [mine, *_] = rows(world, Event, Event.workspace_id == bolt.id)

    listed = world.client.get("/api/events?status=dead", headers=bolt.key).json()["events"]
    refused = world.client.post(f"/api/events/{mine.id}/retry", headers=acme.key)
    retried = world.client.post(f"/api/events/{mine.id}/retry", headers=bolt.key)

    assert {e["id"] for e in listed} == {
        e.id for e in rows(world, Event, Event.workspace_id == bolt.id)
    }
    assert (refused.status_code, retried.status_code) == (404, 200)


def wait_until(done, seconds: float = 10) -> bool:
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if done():
            return True
        time.sleep(0.02)
    return False


def test_an_endpoint_that_hangs_holds_up_nobody_elses_events(world, net, two):
    acme, bolt = two
    let_go, hanging = threading.Event(), threading.Event()

    def hang(request):
        hanging.set()
        let_go.wait(20)
        return httpx.Response(200)

    net.does["bolt.example"] = hang
    write_in(world, bolt)
    thread = EventThread(sender(world, net), world.factory, world.clock, 0.01)
    thread.start()
    try:
        assert hanging.wait(10)
        for n in (1, 2, 3):
            write_in(world, acme, n=n)
        assert wait_until(lambda: len(types_to(net, "acme")) == 4)
        # Bolt's first is still on its way, its later one waits behind it, and no second pass
        # over it was started meanwhile.
        assert types_to(net, "bolt") == ["lead.created"]
        let_go.set()
        assert wait_until(lambda: len(types_to(net, "bolt")) == 2)
    finally:
        let_go.set()
        thread.stop()
    assert types_to(net, "acme") == ["lead.created"] + ["message.received"] * 3
    assert types_to(net, "bolt") == ["lead.created", "message.received"]


def test_an_endpoint_down_for_hours_delays_only_its_own(world, net, two):
    acme, bolt = two
    net.does["bolt.example"] = lambda request: httpx.Response(503)
    one = sender(world, net)

    for hour in range(5):
        for space in two:
            write_in(world, space, n=hour)
            one.deliver_due(world.factory, now=world.clock(), workspace_id=space.id)
        waiting = rows(world, Event, Event.status == "pending")
        assert {e.workspace_id for e in waiting} == {bolt.id}
        world.clock.at += timedelta(hours=1)
    assert len(types_to(net, "acme")) == 6
    assert set(types_to(net, "bolt")) == {"lead.created"}

    del net.does["bolt.example"]
    net.requests.clear()
    one.deliver_due(world.factory, now=world.clock(), workspace_id=bolt.id)
    assert types_to(net, "bolt") == ["lead.created"] + ["message.received"] * 5


def test_each_system_sets_its_own_addresses(world, net, two):
    acme, bolt = two
    before = world.client.get("/api/integration", headers=bolt.key).json()
    body = {
        "relay": {"send_url": "https://moved.example/send", "secret": "m" * 40},
        "events": {"url": "https://moved.example/events", "secret": "n" * 40},
    }

    put = world.client.put("/api/integration", headers=acme.key, json=body)

    assert put.status_code == 200, put.text
    assert put.json()["relay"]["send_url"] == "https://moved.example/send"
    assert put.json()["events"]["source"] == "api"
    assert before["relay"]["send_url"] == "https://bolt.example/send"
    assert world.client.get("/api/integration", headers=bolt.key).json() == before
    ours = world.client.get("/api/integration", headers={"Authorization": f"Bearer {ENV_KEY}"})
    assert ours.json()["events"]["source"] == "env"
    lead_id = write_in(world, acme)
    world.client.post(
        f"/api/leads/{lead_id}/reply",
        headers=acme.key,
        json={"decided_by": "Mira", "text": "Hello"},
    )
    sender(world, net).deliver_due(world.factory, now=world.clock(), workspace_id=acme.id)
    assert {r.url.host for r in net.requests} == {"moved.example"}
    [relayed] = net.to("/send")
    assert signed_by(relayed, "m" * 40)


def test_events_can_be_set_over_the_api_alone(world):
    quiet = make(world, "quiet", events=False)
    body = {"relay": None, "events": {"url": "https://quiet.example/events", "secret": "q" * 40}}
    assert world.client.put("/api/integration", headers=quiet.key, json=body).status_code == 200

    write_in(world, quiet)

    assert [e.type for e in rows(world, Event)] == ["lead.created", "message.received"]
    assert owners(world, Event) == {quiet.id}
    with world.factory() as session:
        assert events.enabled(session, quiet.id)


# ---------------------------------------------------------------- templates and the number


def test_templates_are_read_from_the_workspaces_own_account(world, net, two):
    acme, _ = two
    bare = make(world, "bare", whatsapp=False)

    deps(world).templates_source_for(acme.id).fetch()

    [request] = net.requests
    assert "/acme-account/message_templates" in str(request.url)
    assert request.headers["Authorization"] == "Bearer acme-token"
    assert deps(world).templates_source_for(bare.id) is None


def test_a_workspace_without_knowledge_cant_refresh_into_the_default_ones(world, net, two):
    acme, _ = two
    before = world.holder.current.version

    refused = world.client.post(
        "/api/knowledge/templates/refresh", headers=acme.key, json={"decided_by": "Mira"}
    )

    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "knowledge_not_ready"
    assert net.requests == [] and world.holder.current.version == before


def test_the_check_asks_about_the_workspaces_own_number(world, net, two):
    acme, _ = two
    net.does["graph.facebook.com"] = lambda request: httpx.Response(
        200, json={"display_phone_number": "+91 1", "verified_name": "Acme", "quality_rating": "X"}
    )

    checked = world.client.post("/api/settings/whatsapp/check", headers=acme.key)

    assert checked.status_code == 200, checked.text
    [request] = net.requests
    assert f"/{acme.number}" in str(request.url)
    assert world.channel.checks == 0


def test_a_stored_setting_never_falls_back_to_env(world, net):
    """The default workspace's `.env` number, relay and topic are nobody else's."""
    bare = make(world, "bare", whatsapp=False, relay=False, events=False)
    relay = deps(world).core_for(bare.id).channels["relay"]

    assert world.integration.events(1) is not None
    assert world.integration.events(bare.id) is None and world.integration.relay(bare.id) is None
    with pytest.raises(ChannelError):
        relay.send_text(
            "x", "y", context=SimpleNamespace(lead_id=1, draft_id=None, idempotency_key="k")
        )
    with world.factory() as session:
        world.settings.save(
            session, 1, {"ntfy_topic": "defaults"}, who=Who("host"), now=world.clock()
        )
    deps(world).notifier_for(bare.id).notify("Title", "Body", "https://x.example")
    [alert] = net.requests
    assert alert.url.path == f"/{HOST_TOPIC}"
