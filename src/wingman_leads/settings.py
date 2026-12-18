"""Runtime settings, read from the environment and an optional `.env` file."""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from wingman_leads.assistant.models import SUPPORTED_MODELS, Effort, supported_model

_ENV = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


class DatabaseSettings(BaseSettings):
    """Just the database location, so tools like Alembic can read it without the app's secrets."""

    model_config = _ENV

    database_url: str = "sqlite:///./data/wingman.db"


class KnowledgeSettings(BaseSettings):
    """Just the knowledge folder, so `wingman check` runs without the app's secrets."""

    model_config = _ENV

    knowledge_dir: Path = Path("./knowledge")
    # Sent as a bearer token when settings.yaml sets offerings_url.
    offerings_api_token: SecretStr | None = None


class Settings(DatabaseSettings, KnowledgeSettings):
    model_config = _ENV

    # Only the starting values: a model and effort chosen on the Settings page are stored in the
    # database and win over these. Unset, drafts use the cheapest supported model.
    wingman_model: str | None = None
    wingman_effort: Effort = "medium"
    drafter: Literal["claude", "fake"] = "claude"
    # Read here so a key kept only in `.env` reaches the client; unset, the SDK finds its own
    # credentials (an exported ANTHROPIC_API_KEY or other SDK authentication).
    anthropic_api_key: SecretStr | None = None

    dashboard_password: SecretStr
    session_secret: SecretStr

    ntfy_url: str | None = None
    ntfy_topic: str | None = None

    public_base_url: str = "http://localhost:8000"
    simulator_enabled: bool = True
    worker_interval_seconds: float = 2.0
    # With offerings_url in settings.yaml: how often the offerings are fetched again, and where
    # the last accepted copy is kept for a start while the API is down.
    offerings_refresh_seconds: float = Field(default=300, gt=0)
    offerings_saved_copy: Path = Path("./data/offerings.json")

    # When a category is offered for automatic sending: at least this many drafts decided by
    # the owner, and at least this share of them sent unedited.
    auto_ready_min_decided: int = Field(default=20, ge=1)
    auto_ready_min_unedited_rate: float = Field(default=0.9, ge=0, le=1)

    @field_validator("wingman_model")
    @classmethod
    def _supported_model(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            return None  # `WINGMAN_MODEL=` left blank in .env means "not set"
        if value is not None and supported_model(value) is None:
            names = ", ".join(m.id for m in SUPPORTED_MODELS)
            raise ValueError(f"'{value}' is not a supported model; use one of {names}")
        return value


def get_settings() -> Settings:
    """Build settings fresh on every call (no caching), so changes to the environment apply."""
    return Settings()


def get_knowledge_dir() -> Path:
    """The knowledge folder from the environment or `.env`, without requiring any secrets."""
    return KnowledgeSettings().knowledge_dir
