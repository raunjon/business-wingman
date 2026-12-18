"""Runtime settings, read from the environment and an optional `.env` file."""

from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


class DatabaseSettings(BaseSettings):
    """Just the database location, so tools like Alembic can read it without the app's secrets."""

    model_config = _ENV

    database_url: str = "sqlite:///./data/wingman.db"


class KnowledgeSettings(BaseSettings):
    """Just the knowledge folder, so `wingman check` runs without the app's secrets."""

    model_config = _ENV

    knowledge_dir: Path = Path("./knowledge")


class Settings(DatabaseSettings, KnowledgeSettings):
    model_config = _ENV

    wingman_model: str = "claude-opus-5-5"
    wingman_effort: Literal["low", "medium", "high"] = "medium"
    drafter: Literal["claude", "fake"] = "claude"

    dashboard_password: SecretStr
    session_secret: SecretStr

    ntfy_url: str | None = None
    ntfy_topic: str | None = None

    public_base_url: str = "http://localhost:8000"
    simulator_enabled: bool = True
    worker_interval_seconds: float = 2.0


def get_settings() -> Settings:
    """Build settings fresh on every call (no caching), so changes to the environment apply."""
    return Settings()


def get_knowledge_dir() -> Path:
    """The knowledge folder from the environment or `.env`, without requiring any secrets."""
    return KnowledgeSettings().knowledge_dir
