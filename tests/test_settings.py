import pytest
from pydantic import ValidationError

from wingman_leads.settings import get_settings


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Run each test in an empty folder so a developer's real .env is never read."""
    monkeypatch.chdir(tmp_path)
    for name in ("DASHBOARD_PASSWORD", "SESSION_SECRET", "WINGMAN_EFFORT", "WINGMAN_MODEL"):
        monkeypatch.delenv(name, raising=False)


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s")
    monkeypatch.setenv("WINGMAN_EFFORT", "high")

    settings = get_settings()

    assert settings.wingman_effort == "high"
    assert settings.wingman_model == "claude-opus-5-5"
    assert settings.dashboard_password.get_secret_value() == "pw"
    assert settings.simulator_enabled is True
    assert settings.worker_interval_seconds == 2.0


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
