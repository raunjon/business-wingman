"""The running app on the default workspace's stored settings (BW-120): used without a restart, and
never shown."""

import hashlib
import hmac
import json

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from world import EVENTCO, EVENTS_SECRET, EVENTS_URL, PASSWORD, WHATSAPP_SETTINGS, World

from wingman_leads.assistant.drafter import ClaudeDrafter, FakeDrafter
from wingman_leads.channels.relay import verify_signature
from wingman_leads.core.event_sender import EventSender
from wingman_leads.core.live import cursor
from wingman_leads.core.settings_changes import Who
from wingman_leads.db.base import Base, make_engine, utcnow
from wingman_leads.db.models import Event
from wingman_leads.notify.base import NullNotifier
from wingman_leads.notify.ntfy import NtfyNotifier
from wingman_leads.settings import Settings
from wingman_leads.web.app import build_deps, create_app

API_KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {API_KEY}"}
KEY = Fernet.generate_key().decode()
HOOK = "/webhooks/whatsapp"
RELAY = "https://system.example.com/relay"
RELAY_SECRET = "relay-secret-0123456789abcdef0123456789"
STORED = {
    **WHATSAPP_SETTINGS,
    "relay_send_url": RELAY,
    "relay_secret": RELAY_SECRET,
    "events_url": EVENTS_URL,
    "events_secret": EVENTS_SECRET,
    "ntfy_topic": "a-secret-topic",
}
HIDDEN = [v for k, v in STORED.items() if k.endswith(("_token", "_secret", "_topic"))]


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=API_KEY, settings={"wingman_secrets_key": KEY})
    yield w
    w.engine.dispose()


def save(w, changes, workspace_id=1):
    with w.factory() as session:
        w.settings.save(session, workspace_id, changes, who=Who("host"), now=utcnow())


def test_no_page_api_answer_or_event_shows_a_stored_secret(world, caplog):
    save(world, STORED)
    save(world, {"wingman_effort": "low"})
    world.login()

    pages = ["/settings", "/knowledge", "/"]
    api = ["/api/settings", "/api/settings/history", "/api/integration", "/api/events"]
    texts = [world.client.get(path).text for path in pages]
    for path in api:
        r = world.client.get(path, headers=AUTH)
        assert r.status_code == 200, r.text
        texts.append(r.text)
    with world.factory() as session:
        texts += [json.dumps(e.payload) for e in session.scalars(select(Event))]

    assert '"workspace"' in "".join(texts)
    for secret in HIDDEN:
        assert not any(secret in t for t in [*texts, caplog.text])


def test_the_relay_and_events_set_here_are_used_and_the_api_still_wins(world):
    save(world, {k: v for k, v in STORED.items() if k.startswith(("relay", "events"))})

    got = world.client.get("/api/integration", headers=AUTH).json()
    assert got["relay"] == {"send_url": RELAY, "secret_set": True, "source": "settings"}
    assert got["events"]["source"] == "settings"
    world.login()
    assert "stored in Wingman&#39;s settings" in world.client.get("/settings").text.replace(
        "'", "&#39;"
    )

    world.inbound()
    posted = []

    def accept(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(accept))
    EventSender(client=client, target=world.integration.events).deliver_due(
        world.factory, now=world.clock()
    )
    assert posted
    for r in posted:
        assert str(r.url) == EVENTS_URL
        stamp, signature = r.headers["X-Wingman-Timestamp"], r.headers["X-Wingman-Signature-256"]
        assert verify_signature(EVENTS_SECRET, r.content, stamp, signature)

    sent = {"relay": {"send_url": RELAY + "/api", "secret": RELAY_SECRET}, "events": None}
    assert world.client.put("/api/integration", json=sent, headers=AUTH).status_code == 200
    got = world.client.get("/api/integration", headers=AUTH).json()
    assert (got["relay"]["source"], got["events"]["source"]) == ("api", "settings")


def test_metas_webhook_opens_and_closes_with_the_settings(world):
    params = {
        "hub.mode": "subscribe",
        "hub.verify_token": WHATSAPP_SETTINGS["whatsapp_verify_token"],
        "hub.challenge": "42",
    }
    body = b"{}"
    digest = hmac.new(WHATSAPP_SETTINGS["whatsapp_app_secret"].encode(), body, hashlib.sha256)
    headers = {"X-Hub-Signature-256": f"sha256={digest.hexdigest()}"}
    assert world.client.get(HOOK, params=params).status_code == 404
    assert world.client.post(HOOK, content=body, headers=headers).status_code == 404

    save(world, WHATSAPP_SETTINGS)
    assert world.client.get(HOOK, params=params).text == "42"
    assert world.client.post(HOOK, content=body, headers=headers).status_code == 200
    settings = world.client.get("/api/settings", headers=AUTH).json()
    assert settings["whatsapp"]["connected"] is True

    save(world, {"whatsapp_app_secret": "another-app-secret"})
    assert world.client.post(HOOK, content=body, headers=headers).status_code == 403

    save(world, dict.fromkeys(WHATSAPP_SETTINGS))
    assert world.client.get(HOOK, params=params).status_code == 404


def test_the_thresholds_and_starting_model_apply_at_once(world):
    save(world, {"auto_ready_min_decided": 3, "wingman_model": "claude-opus-5-5"})

    got = world.client.get("/api/settings", headers=AUTH).json()
    assert got["ready_when"]["min_decided"] == 3
    assert got["drafting"]["model"] == "claude-opus-5-5"


def test_another_workspaces_settings_change_nothing_here(world):
    before = world.client.get("/api/settings", headers=AUTH).json()

    save(world, {**STORED, "auto_ready_min_decided": 3}, workspace_id=2)

    assert world.client.get("/api/settings", headers=AUTH).json() == before
    assert world.client.get(HOOK).status_code == 404
    assert world.client.get("/api/settings/history", headers=AUTH).json() == {"changes": []}
    assert world.client.get("/api/integration", headers=AUTH).json()["relay"]["source"] is None


def test_a_change_moves_the_live_cursor(world):
    seen = []
    for changes in ({"wingman_effort": "low"}, {"wingman_effort": None}):
        with world.factory() as session:
            seen.append(cursor(session))
        save(world, changes)
    with world.factory() as session:
        seen.append(cursor(session))
    assert len(set(seen)) == 3


# ---------------------------------------------------------------- built as `wingman serve` does


def deps_on(url: str, **values):
    settings = Settings(
        dashboard_password=PASSWORD,
        session_secret="test",
        database_url=url,
        knowledge_dir=EVENTCO,
        drafter="fake",
        ntfy_url="https://ntfy.example.com",
        wingman_secrets_key=KEY,
        _env_file=None,
        **values,
    )
    return build_deps(settings)


def test_what_is_built_from_the_settings_is_rebuilt_on_a_change_and_at_start(tmp_path):
    url = f"sqlite:///{tmp_path / 'wingman.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    deps = deps_on(url)
    create_app(deps, start_worker=False)
    assert set(deps.core.channels) == {"simulator", "relay"}
    assert isinstance(deps.drafter, FakeDrafter) and deps.claude is None
    assert isinstance(deps.notifier, NullNotifier) and deps.templates_source is None

    changes = {
        **WHATSAPP_SETTINGS,
        "whatsapp_business_account_id": "99",
        "drafter": "claude",
        "anthropic_api_key": "sk-stored",
        "ntfy_topic": "topic",
    }
    with deps.session_factory() as session:
        deps.workspace_settings.save(session, 1, changes, who=Who(), now=utcnow())

    # The same after a restart, where they are read once the tables are known to exist.
    restarted = deps_on(url)
    create_app(restarted, start_worker=False)
    for one in (deps, restarted):
        assert set(one.core.channels) == {"simulator", "relay", "whatsapp_cloud"}
        assert isinstance(one.drafter, ClaudeDrafter) and one.claude.api_key == "sk-stored"
        assert isinstance(one.notifier, NtfyNotifier) and one.templates_source is not None
