from pathlib import Path

import pytest
from pydantic import ValidationError

from wingman_leads.settings import get_knowledge_dir, get_settings

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Run each test in an empty folder so a developer's real .env is never read."""
    monkeypatch.chdir(tmp_path)
    for name in (
        "DASHBOARD_PASSWORD",
        "SESSION_SECRET",
        "WINGMAN_EFFORT",
        "WINGMAN_MODEL",
        "KNOWLEDGE_DIR",
        "AUTO_READY_MIN_DECIDED",
        "AUTO_READY_MIN_UNEDITED_RATE",
        "WHATSAPP_ACCESS_TOKEN",
        "WHATSAPP_PHONE_NUMBER_ID",
        "WHATSAPP_BUSINESS_ACCOUNT_ID",
        "WHATSAPP_GRAPH_VERSION",
        "WHATSAPP_APP_SECRET",
        "WHATSAPP_VERIFY_TOKEN",
        "WINGMAN_API_KEY",
        "RELAY_SEND_URL",
        "RELAY_SECRET",
        "EVENTS_URL",
        "EVENTS_SECRET",
        "EVENTS_INTERVAL_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s")
    monkeypatch.setenv("WINGMAN_EFFORT", "high")

    settings = get_settings()

    assert settings.wingman_effort == "high"
    assert settings.wingman_model is None  # unset: drafts start on the cheapest model
    assert settings.dashboard_password.get_secret_value() == "pw"
    assert settings.simulator_enabled is True
    assert settings.worker_interval_seconds == 2.0


def test_auto_ready_thresholds(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s")
    settings = get_settings()
    assert (settings.auto_ready_min_decided, settings.auto_ready_min_unedited_rate) == (20, 0.9)

    monkeypatch.setenv("AUTO_READY_MIN_DECIDED", "30")
    monkeypatch.setenv("AUTO_READY_MIN_UNEDITED_RATE", "0.95")
    settings = get_settings()
    assert (settings.auto_ready_min_decided, settings.auto_ready_min_unedited_rate) == (30, 0.95)

    monkeypatch.setenv("AUTO_READY_MIN_UNEDITED_RATE", "1.5")
    with pytest.raises(ValidationError, match="auto_ready_min_unedited_rate"):
        get_settings()


def test_settings_requires_password(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "s")

    with pytest.raises(ValidationError, match="dashboard_password"):
        get_settings()


def test_settings_read_dotenv_file(tmp_path):
    (tmp_path / ".env").write_text("DASHBOARD_PASSWORD=from-file\nSESSION_SECRET=s\n")

    assert get_settings().dashboard_password.get_secret_value() == "from-file"


def test_settings_reject_unknown_effort(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s")
    monkeypatch.setenv("WINGMAN_EFFORT", "extreme")

    with pytest.raises(ValidationError, match="wingman_effort"):
        get_settings()


def test_settings_take_a_supported_starting_model(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s")
    monkeypatch.setenv("WINGMAN_MODEL", "claude-opus-5-5")
    assert get_settings().wingman_model == "claude-opus-5-5"

    monkeypatch.setenv("WINGMAN_MODEL", "")
    assert get_settings().wingman_model is None

    monkeypatch.setenv("WINGMAN_MODEL", "gpt-5")
    with pytest.raises(ValidationError, match="not a supported model"):
        get_settings()


def test_knowledge_dir_needs_no_secrets(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_DIR", "/srv/knowledge")

    assert get_knowledge_dir() == Path("/srv/knowledge")


def test_knowledge_dir_default():
    assert get_knowledge_dir() == Path("./knowledge")


def test_anthropic_key_from_dot_env_reaches_the_claude_client(tmp_path, monkeypatch):
    from wingman_leads.web.app import build_deps

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    (tmp_path / ".env").write_text(
        "ANTHROPIC_API_KEY=sk-from-dotenv\nDASHBOARD_PASSWORD=pw\nSESSION_SECRET=s\n"
        f"KNOWLEDGE_DIR={EXAMPLES / 'eventco'}\nDATABASE_URL=sqlite:///{tmp_path / 'w.db'}\n"
    )

    deps = build_deps(get_settings())

    assert deps.drafter._client.api_key == "sk-from-dotenv"


@pytest.fixture
def required(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s")


def test_whatsapp_unset_means_simulator_only(required):
    settings = get_settings()

    assert not settings.whatsapp_configured
    assert settings.whatsapp_access_token is None
    assert settings.whatsapp_graph_version == "v23.0"


def test_whatsapp_blank_values_count_as_unset(required, monkeypatch):
    for name in (
        "ACCESS_TOKEN",
        "PHONE_NUMBER_ID",
        "BUSINESS_ACCOUNT_ID",
        "APP_SECRET",
        "VERIFY_TOKEN",
    ):
        monkeypatch.setenv(f"WHATSAPP_{name}", "  ")

    settings = get_settings()

    assert not settings.whatsapp_configured
    assert settings.whatsapp_phone_number_id is None


WHATSAPP = {
    "WHATSAPP_ACCESS_TOKEN": "EAAG-secret",
    "WHATSAPP_PHONE_NUMBER_ID": "1065",
    "WHATSAPP_APP_SECRET": "app-secret-value",
    "WHATSAPP_VERIFY_TOKEN": "verify-token-value",
}


def test_whatsapp_configured(required, monkeypatch):
    for name, value in WHATSAPP.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("WHATSAPP_GRAPH_VERSION", "v24.0")

    settings = get_settings()

    assert settings.whatsapp_configured
    assert settings.whatsapp_access_token.get_secret_value() == "EAAG-secret"
    assert settings.whatsapp_app_secret.get_secret_value() == "app-secret-value"
    assert settings.whatsapp_verify_token.get_secret_value() == "verify-token-value"
    assert settings.whatsapp_graph_version == "v24.0"
    for secret in ("EAAG-secret", "app-secret-value", "verify-token-value"):
        assert secret not in repr(settings)


def test_token_and_business_account_alone_read_templates_without_connecting_a_number(
    required, monkeypatch
):
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "EAAG-secret")
    monkeypatch.setenv("WHATSAPP_BUSINESS_ACCOUNT_ID", "2001")

    settings = get_settings()

    assert settings.templates_configured
    assert not settings.whatsapp_configured


def test_a_full_whatsapp_configuration_with_the_business_account_reads_templates_too(
    required, monkeypatch
):
    for name, value in WHATSAPP.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("WHATSAPP_BUSINESS_ACCOUNT_ID", "2001")

    settings = get_settings()

    assert settings.whatsapp_configured and settings.templates_configured


def test_without_the_business_account_there_are_no_templates_to_read(required, monkeypatch):
    for name, value in WHATSAPP.items():
        monkeypatch.setenv(name, value)

    assert not get_settings().templates_configured


def test_the_token_alone_says_what_each_use_needs(required, monkeypatch):
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "EAAG-secret")

    with pytest.raises(ValidationError) as raised:
        get_settings()

    message = str(raised.value)
    assert "WHATSAPP_BUSINESS_ACCOUNT_ID" in message  # to read templates
    assert "WHATSAPP_PHONE_NUMBER_ID" in message  # to send and receive
    assert "EAAG-secret" not in message


@pytest.mark.parametrize(
    ("present", "missing"),
    [
        ({"WHATSAPP_ACCESS_TOKEN": "EAAG-secret"}, "WHATSAPP_PHONE_NUMBER_ID"),
        ({"WHATSAPP_PHONE_NUMBER_ID": "1065"}, "WHATSAPP_ACCESS_TOKEN"),
        ({"WHATSAPP_BUSINESS_ACCOUNT_ID": "2001"}, "WHATSAPP_ACCESS_TOKEN"),
        ({"WHATSAPP_VERIFY_TOKEN": "v"}, "WHATSAPP_APP_SECRET"),
        # Sending set up without the webhook: messages would never arrive.
        (
            {"WHATSAPP_ACCESS_TOKEN": "EAAG-secret", "WHATSAPP_PHONE_NUMBER_ID": "1065"},
            "WHATSAPP_APP_SECRET",
        ),
        (
            {k: v for k, v in WHATSAPP.items() if k != "WHATSAPP_VERIFY_TOKEN"},
            "WHATSAPP_VERIFY_TOKEN",
        ),
    ],
)
def test_half_a_whatsapp_configuration_is_refused(required, monkeypatch, present, missing):
    for name, value in present.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError) as raised:
        get_settings()

    assert missing in str(raised.value)
    for secret in ("EAAG-secret", "app-secret-value"):
        assert secret not in str(raised.value)


@pytest.mark.parametrize("version", ["23.0", "v23", "latest", "v23.0/x"])
def test_whatsapp_graph_version_must_look_like_one(required, monkeypatch, version):
    monkeypatch.setenv("WHATSAPP_GRAPH_VERSION", version)

    with pytest.raises(ValidationError):
        get_settings()


def test_api_key_unset_or_blank_means_no_api(required, monkeypatch):
    assert get_settings().wingman_api_key is None
    monkeypatch.setenv("WINGMAN_API_KEY", "   ")
    assert get_settings().wingman_api_key is None


def test_api_key_is_read(required, monkeypatch):
    monkeypatch.setenv("WINGMAN_API_KEY", "k" * 32)
    assert get_settings().wingman_api_key.get_secret_value() == "k" * 32


def test_a_short_api_key_is_refused_without_repeating_it(required, monkeypatch):
    monkeypatch.setenv("WINGMAN_API_KEY", "short-key-1234")

    with pytest.raises(ValidationError) as caught:
        get_settings()

    assert "WINGMAN_API_KEY" in str(caught.value)
    assert "short-key-1234" not in str(caught.value)


def test_relay_unset_means_no_relay(required):
    settings = get_settings()
    assert not settings.relay_configured


def test_relay_configured(required, monkeypatch):
    monkeypatch.setenv("RELAY_SEND_URL", "https://operator.example.com/send")
    monkeypatch.setenv("RELAY_SECRET", "s" * 32)

    settings = get_settings()

    assert settings.relay_configured
    assert settings.relay_secret.get_secret_value() == "s" * 32


@pytest.mark.parametrize(
    ("env", "named"),
    [
        ({"RELAY_SEND_URL": "https://operator.example.com/send"}, "RELAY_SECRET"),
        ({"RELAY_SECRET": "s" * 32}, "RELAY_SEND_URL"),
        ({"RELAY_SEND_URL": "ftp://x", "RELAY_SECRET": "s" * 32}, "RELAY_SEND_URL"),
        (
            {"RELAY_SEND_URL": "https://x.example.com", "RELAY_SECRET": "short-secret"},
            "RELAY_SECRET",
        ),
    ],
)
def test_half_or_bad_relay_configuration_is_refused(required, monkeypatch, env, named):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError) as caught:
        get_settings()

    assert named in str(caught.value)
    assert "short-secret" not in str(caught.value)


def test_events_unset_means_off(required):
    assert not get_settings().events_configured


def test_events_configured(required, monkeypatch):
    monkeypatch.setenv("EVENTS_URL", "https://operator.example.com/events")
    monkeypatch.setenv("EVENTS_SECRET", "e" * 32)

    settings = get_settings()

    assert settings.events_configured
    assert settings.events_interval_seconds == 5.0


@pytest.mark.parametrize(
    ("env", "named"),
    [
        ({"EVENTS_URL": "https://operator.example.com/events"}, "EVENTS_SECRET"),
        ({"EVENTS_SECRET": "e" * 32}, "EVENTS_URL"),
        ({"EVENTS_URL": "ftp://x", "EVENTS_SECRET": "e" * 32}, "EVENTS_URL"),
        (
            {"EVENTS_URL": "https://x.example.com", "EVENTS_SECRET": "short-secret"},
            "EVENTS_SECRET",
        ),
    ],
)
def test_half_or_bad_events_configuration_is_refused(required, monkeypatch, env, named):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError) as caught:
        get_settings()

    assert named in str(caught.value)
    assert "short-secret" not in str(caught.value)


def test_knowledge_repo_settings(monkeypatch):
    """BW-111: unset, there is no repo; set, it needs a token, and the parts are checked."""
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s")
    settings = get_settings()
    assert settings.knowledge_repo is None and not settings.knowledge_repo_configured
    assert (settings.knowledge_branch, settings.knowledge_path) == ("master", "knowledge")
    assert settings.knowledge_sync_seconds == 300

    monkeypatch.setenv("KNOWLEDGE_REPO", "acme/knowledge")
    with pytest.raises(ValidationError, match="KNOWLEDGE_GITHUB_TOKEN is not"):
        get_settings()

    monkeypatch.setenv("KNOWLEDGE_GITHUB_TOKEN", "github_pat_secret")
    monkeypatch.setenv("KNOWLEDGE_PATH", "/docs/knowledge/")
    settings = get_settings()
    assert settings.knowledge_repo_configured
    assert settings.knowledge_path == "docs/knowledge"
    assert "github_pat_secret" not in repr(settings)

    for name, value in [
        ("KNOWLEDGE_REPO", "not a repo"),
        ("KNOWLEDGE_BRANCH", "../main"),
        ("KNOWLEDGE_PATH", "../etc"),
        ("KNOWLEDGE_SYNC_SECONDS", "0"),
    ]:
        with monkeypatch.context() as m:
            m.setenv(name, value)
            with pytest.raises(ValidationError):
                get_settings()

    monkeypatch.setenv("KNOWLEDGE_REPO", "  ")
    assert get_settings().knowledge_repo is None


def test_knowledge_webhook_secret(monkeypatch):
    """BW-112: the webhook is served only with a repo and a long secret."""
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s")
    monkeypatch.setenv("KNOWLEDGE_WEBHOOK_SECRET", "x" * 32)
    assert not get_settings().knowledge_webhook_configured  # no repo

    monkeypatch.setenv("KNOWLEDGE_REPO", "acme/knowledge")
    monkeypatch.setenv("KNOWLEDGE_GITHUB_TOKEN", "github_pat_secret")
    assert get_settings().knowledge_webhook_configured

    monkeypatch.setenv("KNOWLEDGE_WEBHOOK_SECRET", "short")
    with pytest.raises(ValidationError, match="KNOWLEDGE_WEBHOOK_SECRET is shorter"):
        get_settings()
    monkeypatch.setenv("KNOWLEDGE_WEBHOOK_SECRET", " ")
    assert not get_settings().knowledge_webhook_configured


def test_knowledge_draft_settings(monkeypatch):
    """BW-113: the draft branch and the commit author, with a branch that isn't the base."""
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s")
    settings = get_settings()
    assert settings.knowledge_draft_branch == "wingman/draft"
    assert (settings.knowledge_commit_name, settings.knowledge_commit_email) == (
        "Wingman",
        "wingman@users.noreply.github.com",
    )

    monkeypatch.setenv("KNOWLEDGE_DRAFT_BRANCH", " edits/knowledge ")
    assert get_settings().knowledge_draft_branch == "edits/knowledge"
    for bad in ("", "a..b", "has space", "x;rm"):
        monkeypatch.setenv("KNOWLEDGE_DRAFT_BRANCH", bad)
        with pytest.raises(ValidationError, match="KNOWLEDGE_DRAFT_BRANCH must be a branch"):
            get_settings()
    monkeypatch.setenv("KNOWLEDGE_DRAFT_BRANCH", "master")
    with pytest.raises(ValidationError, match="must differ from KNOWLEDGE_BRANCH"):
        get_settings()
