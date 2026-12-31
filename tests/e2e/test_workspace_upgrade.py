"""A Wingman from before workspaces is upgraded and started with its `.env` as it was (BW-127).

`wingman serve` migrates the old database and starts, with its worker and event threads running,
and the one business goes on: its old leads, its key, its number, its relay and events. The `.env`
has none of the settings workspaces brought (no admin key, secrets key, knowledge root or cap).
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from test_workspace_channels import Net, deliver, delivery, signed_by, wait_until
from test_workspace_claude import Claudes
from test_workspace_migration import single_tenant
from typer.testing import CliRunner
from world import EVENTCO, REPLY, Clock

from wingman_leads import cli
from wingman_leads.db.base import Base
from wingman_leads.settings import Settings
from wingman_leads.web import app as app_module

# After the old rows' times (`AT`).
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
CLAUDE_KEY, API_KEY = "sk-ant-the-old-key", "wk_old_0123456789abcdef0123456789abcdef"
RELAY_SECRET, EVENTS_SECRET = "r" * 40, "e" * 40
ENV = f"""\
ANTHROPIC_API_KEY={CLAUDE_KEY}
DATABASE_URL=sqlite:///old.db
KNOWLEDGE_DIR={EVENTCO}
WINGMAN_MODEL=
DASHBOARD_PASSWORD=old-password
SESSION_SECRET=old-session-secret
NTFY_URL=https://ntfy.example.com
NTFY_TOPIC=old-topic
PUBLIC_BASE_URL=http://testserver
WHATSAPP_ACCESS_TOKEN=old-token
WHATSAPP_PHONE_NUMBER_ID=old-number
WHATSAPP_APP_SECRET=old-app-secret
WHATSAPP_VERIFY_TOKEN=old-verify-token
WINGMAN_API_KEY={API_KEY}
RELAY_SEND_URL=https://old.example/send
RELAY_SECRET={RELAY_SECRET}
EVENTS_URL=https://old.example/events
EVENTS_SECRET={EVENTS_SECRET}
EVENTS_INTERVAL_SECONDS=0.05
WORKER_INTERVAL_SECONDS=0.05
"""


@pytest.fixture
def old(tmp_path, monkeypatch):
    """The old install's folder, started: the client of the running app and what it sends out."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(ENV)
    _, _, engine = single_tenant(tmp_path / "old.db")
    net, claudes, served = Net(), Claudes(), []
    monkeypatch.setattr(app_module, "httpx", SimpleNamespace(Client=net.client))
    monkeypatch.setattr(app_module, "make_claude", claudes.make)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: served.append(app))

    started = CliRunner().invoke(cli.app, ["serve"])

    assert started.exit_code == 0, started.output
    [app] = served
    clock = app.state.deps.clock = Clock(NOW)
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client, net=net, claudes=claudes, engine=engine, clock=clock, folder=tmp_path
        )
    app.state.deps.session_factory.kw["bind"].dispose()
    engine.dispose()


def api(old, method: str, path: str, **body) -> dict:
    headers = {"Authorization": f"Bearer {API_KEY}"}
    answer = old.client.request(method, f"/api{path}", headers=headers, json=body or None)
    assert answer.status_code == 200, (path, answer.text)
    return answer.json()


def test_the_one_business_goes_on_with_its_env_as_it_was(old):
    client, net = old.client, old.net

    # The dashboard: the old password, the old leads, and nothing about workspaces to choose.
    assert client.post("/login", data={"password": "old-password"}).status_code == 200
    page = client.get("/leads").text
    assert "Asha" in page and "Ravi" in page
    assert "workspace-switch" not in page
    assert "Hello" in client.get("/leads/1").text

    # Its system passes a lead in with the old key; the worker drafts on the old Claude key.
    lead_id = api(
        old,
        "post",
        "/messages/inbound",
        external_lead_id="lead-9",
        external_message_id="m-9",
        kind="text",
        body="How much is the Saturday mixer?",
    )["lead_id"]
    old.clock.at += timedelta(minutes=1)
    assert wait_until(lambda: api(old, "get", "/drafts")["drafts"], 30)
    [draft] = api(old, "get", "/drafts")["drafts"]
    assert (draft["lead"]["id"], draft["reply"]) == (lead_id, REPLY)
    assert old.claudes.called() == {CLAUDE_KEY: 1}

    # Approved, it goes to the old relay, and its delivery is reported.
    api(old, "post", f"/drafts/{draft['id']}/send", decided_by="Mira")
    [relayed] = net.to("https://old.example/send")
    assert signed_by(relayed, RELAY_SECRET) and json.loads(relayed.content)["text"] == REPLY
    [reply] = [
        m
        for m in api(old, "get", f"/leads/{lead_id}/messages")["messages"]
        if m["direction"] == "out"
    ]
    api(old, "post", f"/messages/{reply['id']}/status", status="delivered")

    # A payment moves it on, and the ticket converts it.
    api(
        old,
        "post",
        "/leads/events",
        external_lead_id="lead-9",
        external_event_id="pay-9",
        event="payment_received",
        occurred_at=old.clock().isoformat(),
    )
    api(
        old,
        "post",
        "/messages/outbound",
        external_lead_id="lead-9",
        external_message_id="ticket-9",
        text="You're in!",
        template="ticket_confirmation",
    )
    assert wait_until(lambda: api(old, "get", f"/leads/{lead_id}")["stage"]["id"] == "ticket", 30)
    assert len(api(old, "get", f"/leads/{lead_id}")["conversions"]) == 1

    # An old WhatsApp lead writes to the old webhook path and is answered from the old number.
    data = json.loads(delivery("old-number"))
    value = data["entry"][0]["changes"][0]["value"]
    value["contacts"][0]["wa_id"] = value["messages"][0]["from"] = "a"
    value["messages"][0]["timestamp"] = str(int(old.clock().timestamp()))
    body = json.dumps(data).encode()
    assert deliver(old, "/webhooks/whatsapp", body, "old-app-secret").status_code == 200
    assert api(old, "get", "/leads/2/messages")["total"] == 1
    api(old, "post", "/leads/2/reply", decided_by="Mira", text="Hello again")
    sent = net.to("graph.facebook.com")[-1]
    assert sent.url.path.endswith("/old-number/messages")
    assert sent.headers["Authorization"] == "Bearer old-token"

    # Its events, the one still waiting from before included, reach the old address.
    def waiting() -> int:
        return len(api(old, "get", "/events?status=pending")["events"])

    assert wait_until(lambda: waiting() == 0, 30)
    posted = net.to("https://old.example/events")
    assert all(signed_by(r, EVENTS_SECRET) for r in posted)
    assert "e1" in {r.headers["X-Wingman-Event-Id"] for r in posted}
    assert {r.headers["X-Wingman-Event"] for r in posted} >= {
        "lead.created",
        "draft.needs_approval",
        "message.sent",
        "lead.stage_changed",
        "lead.converted",
    }

    # Everything is the default workspace's, the only one, and nobody can make another: there is
    # no admin API without a key for it.
    with old.engine.connect() as connection:
        spaces = connection.execute(text("SELECT id, slug, status FROM workspaces")).all()
        assert spaces == [(1, "default", "active")]
        for table in Base.metadata.sorted_tables:
            if "workspace_id" in table.c:
                assert set(connection.scalars(select(table.c.workspace_id))) <= {1}, table.name
    assert client.get("/api/admin/workspaces").status_code == 404
    assert (old.folder / ".env").read_text() == ENV
