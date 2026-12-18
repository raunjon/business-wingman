"""Runtime settings, read from the environment and an optional `.env` file."""

from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class KnowledgeSettings(BaseSettings):
    """The settings `wingman check` needs; it must run without the server's secrets."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    knowledge_dir: Path = Path("./knowledge")


class Settings(KnowledgeSettings):
    database_url: str = "sqlite:///./data/wingman.db"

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
