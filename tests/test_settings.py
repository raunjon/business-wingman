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
