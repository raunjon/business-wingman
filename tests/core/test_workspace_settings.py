"""Each workspace's own settings (BW-120): what resolves, what is refused, how secrets are kept."""

import base64
import logging
import os
import re
import traceback
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr, ValidationError
from sqlalchemy import select, text

import wingman_leads
from wingman_leads.core.integration import Integration
from wingman_leads.core.secrets import SecretsKeyError
from wingman_leads.core.settings_changes import Who
from wingman_leads.core.workspace_settings import (
    NAMES,
    SECRETS,
    InvalidSettings,
    WorkspaceSettings,
)
from wingman_leads.db.base import Base, make_engine, make_session_factory, utcnow
from wingman_leads.db.models import Event, SettingsChange, WorkspaceSetting
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID
from wingman_leads.settings import ResolvedSettings, Settings

OTHER = 2
KEY = Fernet.generate_key().decode()
RELAY = "https://system.example.com/relay"
SECRET = "relay-secret-0123456789abcdef01234wxyz"
ENV = {
    "relay_send_url": "https://env.example.com/relay",
    "relay_secret": "env-relay-secret-0123456789abcdef012345",
    "whatsapp_access_token": "EAAG-env-token",
    "whatsapp_phone_number_id": "1065",
    "whatsapp_app_secret": "env-app-secret",
    "whatsapp_verify_token": "env-verify-token",
    "anthropic_api_key": "sk-env",
    "ntfy_topic": "env-topic",
    "knowledge_dir": "/srv/knowledge",
    "wingman_effort": "high",
    "auto_ready_min_decided": 30,
}
EVENTS = {
    "events_url": "https://system.example.com/events",
    "events_secret": "events-secret-0123456789abcdef01234567",
}


def env(**values) -> Settings:
    return Settings(
        dashboard_password="pw",
        session_secret="s",
        _env_file=None,
        **{"wingman_secrets_key": KEY, **values},
    )


@pytest.fixture
def engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'wingman.db'}")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def factory(engine):
    return make_session_factory(engine, events=True)


def save(ours: WorkspaceSettings, factory, changes, workspace_id=DEFAULT_WORKSPACE_ID):
    with factory() as session:
        return ours.save(session, workspace_id, changes, who=Who("host"), now=utcnow())


def resolve(ours: WorkspaceSettings, factory, workspace_id) -> ResolvedSettings:
    with factory() as session:
        return ours.resolve(session, workspace_id)


def rows(factory, model):
    with factory() as session:
        return list(session.scalars(select(model)))


def test_the_default_workspace_with_nothing_stored_is_exactly_env(factory):
    settings = env(**ENV)
    ours = WorkspaceSettings(settings).load(factory)

    for resolved in (ours.current(), resolve(ours, factory, DEFAULT_WORKSPACE_ID)):
        assert {n: getattr(resolved, n) for n in NAMES} == {n: getattr(settings, n) for n in NAMES}


def test_a_stored_value_wins_over_env_and_clearing_it_goes_back(factory):
    ours = WorkspaceSettings(env(**ENV)).load(factory)

    save(ours, factory, {"relay_send_url": RELAY, "wingman_effort": "low"})

    restarted = WorkspaceSettings(env(**ENV)).load(factory)
    for one in (ours, restarted):
        assert one.current().relay_send_url == RELAY
        assert one.current().relay_secret.get_secret_value() == ENV["relay_secret"]
        assert one.current().wingman_effort == "low"
        assert one.stored_names == {"relay_send_url", "wingman_effort"}

    save(ours, factory, {"relay_send_url": None, "wingman_effort": " "})

    assert ours.current().relay_send_url == ENV["relay_send_url"]
    assert ours.current().wingman_effort == "high"
    assert rows(factory, WorkspaceSetting) == []


def test_another_workspace_takes_nothing_from_env(factory):
    ours = WorkspaceSettings(env(**ENV, **EVENTS)).load(factory)

    resolved = resolve(ours, factory, OTHER)

    assert resolved == ResolvedSettings()
    assert resolved.knowledge_dir is None
    assert not resolved.whatsapp_configured and not resolved.relay_configured
    assert all(getattr(resolved, name) is None for name in SECRETS)


def test_each_workspace_has_its_own(factory):
    ours = WorkspaceSettings(env()).load(factory)
    save(ours, factory, {"ntfy_topic": "theirs", "auto_ready_min_unedited_rate": 0.5}, OTHER)

    assert resolve(ours, factory, OTHER).ntfy_topic == "theirs"
    assert resolve(ours, factory, OTHER).auto_ready_min_unedited_rate == 0.5
    assert ours.current().ntfy_topic is None
    assert ours.stored_names == frozenset()


INVALID = [
    ({"relay_send_url": RELAY}, "RELAY_SECRET is not set"),
    ({"events_secret": SECRET}, "EVENTS_URL is not set"),
    ({"relay_send_url": RELAY, "relay_secret": "too-short"}, "RELAY_SECRET is shorter than 32"),
    ({"relay_send_url": "ftp://x", "relay_secret": SECRET}, "RELAY_SEND_URL must be an http"),
    ({"whatsapp_access_token": "EAAG-half"}, "WhatsApp is half configured"),
    ({"knowledge_repo": "acme/knowledge"}, "KNOWLEDGE_GITHUB_TOKEN is not"),
    ({"knowledge_draft_branch": "master"}, "must differ from KNOWLEDGE_BRANCH"),
    ({"wingman_model": "gpt-5"}, "not a supported model"),
    ({"auto_ready_min_unedited_rate": 1.5}, "AUTO_READY_MIN_UNEDITED_RATE"),
]


@pytest.mark.parametrize("workspace_id", [DEFAULT_WORKSPACE_ID, OTHER])
@pytest.mark.parametrize(("changes", "why"), INVALID)
def test_what_settings_refuses_is_refused_and_nothing_is_written(
    factory, workspace_id, changes, why
):
    with pytest.raises(ValidationError):
        env(**changes)
    ours = WorkspaceSettings(env()).load(factory)

    with pytest.raises(InvalidSettings, match=why) as refused:
        # With a good change beside it: all or nothing.
        save(ours, factory, {"wingman_effort": "low", **changes}, workspace_id)

    shown = "".join(traceback.format_exception(refused.value))
    assert "too-short" not in shown and "EAAG-half" not in shown and SECRET not in shown
    assert rows(factory, WorkspaceSetting) == []
    assert rows(factory, SettingsChange) == [] and rows(factory, Event) == []
    assert ours.current() == WorkspaceSettings(env()).current()


def test_a_change_is_checked_with_what_is_already_stored(factory):
    ours = WorkspaceSettings(env()).load(factory)
    save(ours, factory, {"relay_send_url": RELAY, "relay_secret": SECRET}, OTHER)

    with pytest.raises(InvalidSettings, match="RELAY_SECRET is not set"):
        save(ours, factory, {"relay_secret": None}, OTHER)

    # The secret, which a caller is never shown, needn't be sent again.
    save(ours, factory, {"relay_send_url": RELAY + "/2"}, OTHER)
    resolved = resolve(ours, factory, OTHER)
    assert resolved.relay_send_url == RELAY + "/2"
    assert resolved.relay_secret.get_secret_value() == SECRET


def test_only_a_workspaces_settings_can_be_stored(factory):
    ours = WorkspaceSettings(env()).load(factory)

    with pytest.raises(InvalidSettings, match="dashboard_password is not a workspace's setting"):
        save(ours, factory, {"dashboard_password": "x"})


def test_the_repos_root_and_no_labels_can_be_stored_as_blank(factory):
    ours = WorkspaceSettings(env(knowledge_pr_labels="wingman")).load(factory)

    save(ours, factory, {"knowledge_path": "", "knowledge_pr_labels": ""})

    assert ours.current().knowledge_path == "" and ours.current().knowledge_pr_labels == ""


def test_every_secret_is_ciphertext_and_nothing_shows_one(factory, engine, caplog):
    caplog.set_level(logging.DEBUG)
    ours = WorkspaceSettings(env()).load(factory)
    secrets = {name: f"{name}-0123456789abcdef0123456789abcdef" for name in SECRETS}
    plain = {
        "relay_send_url": RELAY,
        "events_url": EVENTS["events_url"],
        "whatsapp_phone_number_id": "1",
    }

    resolved = save(ours, factory, {**secrets, **plain})

    assert {"relay_secret", "anthropic_api_key", "knowledge_github_token"} < SECRETS
    with engine.connect() as connection:
        stored = dict(connection.execute(text("SELECT name, value FROM workspace_settings")).all())
        dump = "".join(
            str(connection.execute(text(f"SELECT * FROM {table}")).all())
            for table in ("workspace_settings", "settings_changes", "events")
        )
    for name, value in secrets.items():
        assert Fernet(KEY).decrypt(stored[name]).decode() == value
        assert value not in dump and value not in repr(resolved) and value not in caplog.text
    assert stored["relay_send_url"] == RELAY


@pytest.mark.parametrize("workspace_id", [DEFAULT_WORKSPACE_ID, OTHER])
def test_a_change_is_recorded_and_announced_in_the_same_commit(factory, workspace_id):
    ours = WorkspaceSettings(env()).load(factory)
    commits = []
    with factory() as session:
        from sqlalchemy import event

        event.listen(session, "after_commit", lambda s: commits.append(1))
        ours.save(
            session,
            workspace_id,
            {"relay_send_url": RELAY, "relay_secret": SECRET, **EVENTS},
            who=Who("operator", 7),
            now=utcnow(),
        )

    assert commits == [1]
    [change] = rows(factory, SettingsChange)
    assert (change.workspace_id, change.setting, change.target) == (workspace_id, "workspace", None)
    assert (change.by, change.api_key_id) == ("operator", 7)
    assert change.before == dict.fromkeys(("relay_send_url", "relay_secret", *EVENTS))
    assert change.after["relay_send_url"] == RELAY and change.after["relay_secret"] == "…wxyz"
    [sent] = rows(factory, Event)
    assert (sent.workspace_id, sent.type) == (workspace_id, "settings.changed")
    assert sent.payload["data"]["after"] == change.after


def test_a_failed_commit_keeps_nothing(factory):
    ours = WorkspaceSettings(env()).load(factory)
    told = []
    ours.on_change(lambda *change: told.append(change))
    with factory() as session:

        def broken():
            raise RuntimeError("disk full")

        session.commit = broken
        with pytest.raises(RuntimeError):
            ours.save(session, 1, {"wingman_effort": "low"}, who=Who(), now=utcnow())

    assert ours.current().wingman_effort == "medium" and told == []
    for model in (WorkspaceSetting, SettingsChange, Event):
        assert rows(factory, model) == []


def test_another_workspaces_change_is_never_an_event_for_the_host(engine):
    # The default workspace's events are on (.env's), the other has set none. As in the app, a
    # session asks about each workspace (BW-123).
    ours = WorkspaceSettings(env(**EVENTS))
    integration = Integration(ours)
    factory = make_session_factory(engine, events=integration.events_enabled)
    ours.load(factory)
    integration.load(factory)

    save(ours, factory, {"wingman_effort": "low"}, OTHER)

    assert len(rows(factory, SettingsChange)) == 1
    assert rows(factory, Event) == []
    save(ours, factory, {"wingman_effort": "low"})
    assert [e.workspace_id for e in rows(factory, Event)] == [DEFAULT_WORKSPACE_ID]


def following(engine, ours: WorkspaceSettings):
    """The app's own wiring: sessions write events when the integration has somewhere to send."""
    integration = Integration(ours)
    factory = make_session_factory(engine, events=integration.events_enabled)
    ours.load(factory)
    integration.load(factory)
    return integration, factory


def test_the_change_that_turns_events_on_is_itself_an_event(engine):
    ours = WorkspaceSettings(env())
    _, factory = following(engine, ours)

    save(ours, factory, EVENTS)
    [sent] = rows(factory, Event)
    assert sent.payload["data"]["after"]["events_url"] == EVENTS["events_url"]

    # Turning them off leaves nowhere to send that change.
    save(ours, factory, dict.fromkeys(EVENTS))
    assert len(rows(factory, Event)) == 1
    assert len(rows(factory, SettingsChange)) == 2


def test_events_set_over_the_api_are_told_of_a_change(engine):
    ours = WorkspaceSettings(env())
    integration, factory = following(engine, ours)
    with factory() as session:
        integration.save(
            session, relay=None, events=tuple(EVENTS.values()), by="operator", now=utcnow()
        )

    save(ours, factory, {"wingman_effort": "low"})

    assert [e.type for e in rows(factory, Event)] == ["settings.changed"]


def test_a_new_secret_with_the_same_hint_is_still_a_change(factory):
    ours = WorkspaceSettings(env()).load(factory)
    told = []
    ours.on_change(lambda *change: told.append(change))
    save(ours, factory, {"ntfy_topic": "one"})
    save(ours, factory, {"ntfy_topic": "two"})
    save(ours, factory, {"ntfy_topic": "two"})  # as it was: neither kept nor told

    assert ours.current().ntfy_topic == "two"
    assert [c.after for c in rows(factory, SettingsChange)] == [{"ntfy_topic": "set"}] * 2
    assert told == [(DEFAULT_WORKSPACE_ID, frozenset({"ntfy_topic"}))] * 2


def test_a_listener_that_fails_loses_neither_the_change_nor_the_others(factory, caplog):
    ours = WorkspaceSettings(env()).load(factory)
    told = []

    def broken(workspace_id, names):
        raise RuntimeError(SECRET)

    ours.on_change(broken)
    ours.on_change(lambda *change: told.append(change))

    save(ours, factory, {"wingman_effort": "low"}, OTHER)

    assert told == [(OTHER, frozenset({"wingman_effort"}))]
    assert "RuntimeError" in caplog.text and SECRET not in caplog.text


# ---------------------------------------------------------------- the key


def test_without_a_key_no_secret_can_be_stored(factory):
    ours = WorkspaceSettings(env(wingman_secrets_key=None)).load(factory)

    with pytest.raises(InvalidSettings, match="WINGMAN_SECRETS_KEY is not set"):
        save(ours, factory, {"ntfy_topic": "topic"}, OTHER)

    assert rows(factory, WorkspaceSetting) == []
    save(ours, factory, {"wingman_effort": "low"}, OTHER)  # not a secret: no key needed


@pytest.mark.parametrize("workspace_id", [DEFAULT_WORKSPACE_ID, OTHER])
def test_a_stored_secret_needs_its_key_at_start(factory, workspace_id):
    ours = WorkspaceSettings(env()).load(factory)
    save(ours, factory, {"ntfy_topic": "topic"}, workspace_id)

    with pytest.raises(SecretsKeyError, match="WINGMAN_SECRETS_KEY is not set"):
        WorkspaceSettings(env(wingman_secrets_key="")).load(factory)
    with pytest.raises(SecretsKeyError, match="is not the key"):
        another = Fernet.generate_key().decode()
        WorkspaceSettings(env(wingman_secrets_key=another)).load(factory)
    WorkspaceSettings(env()).load(factory)


def test_the_key_openssl_makes_works_and_a_bad_one_is_refused_unseen():
    raw = b"\xfb\xff" + os.urandom(30)  # + and / in plain base64
    settings = env(wingman_secrets_key=base64.b64encode(raw).decode())
    assert isinstance(settings.wingman_secrets_key, SecretStr)
    Fernet(settings.wingman_secrets_key.get_secret_value())

    with pytest.raises(ValidationError, match="WINGMAN_SECRETS_KEY must be 32 random") as refused:
        env(wingman_secrets_key="not-a-key")
    assert "not-a-key" not in str(refused.value)


# ---------------------------------------------------------------- every reader


def test_nothing_reads_a_workspaces_setting_from_the_hosts():
    names = "|".join(sorted([*NAMES, "whatsapp_configured", "templates_configured"]))
    wrong = re.compile(rf"\bdeps\.settings\.({names})\b")
    found = [
        f"{path.name}: {match[0]}"
        for path in Path(wingman_leads.__file__).parent.rglob("*")
        if path.suffix in (".py", ".html")
        for match in wrong.finditer(path.read_text(encoding="utf-8"))
    ]
    assert found == []
