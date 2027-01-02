"""Runtime settings, read from the environment and an optional `.env` file.

Two kinds (BW-120). What belongs to one business (its WhatsApp number, relay, events, knowledge
source, Claude key and model) is declared in `WorkspaceFields`, with the rules that check it. The
rest is the host's, for the whole process, and is declared on the `BaseSettings` classes.

`Settings` is `.env`: the host's settings, and the default workspace's own values. Each workspace's
values, stored in the database and checked by the same rules, are a `ResolvedSettings`
(`core/workspace_settings.py`); code that needs a business's setting reads that, not `Settings`.
"""

import re
from pathlib import Path
from typing import Literal, Self

from cryptography.fernet import Fernet
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from wingman_leads.assistant.models import SUPPORTED_MODELS, Effort, supported_model
from wingman_leads.channels.whatsapp_cloud import DEFAULT_GRAPH_VERSION
from wingman_leads.knowledge.github import REPO_PATTERN

# Errors never repeat the values given: they can be secrets (a token next to a missing setting).
_ENV = SettingsConfigDict(
    env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
)


class DatabaseSettings(BaseSettings):
    """Just the database location, so tools like Alembic can read it without the app's secrets."""

    model_config = _ENV

    database_url: str = "sqlite:///./data/wingman.db"


class KnowledgeFields(BaseModel):
    """Where one business's knowledge comes from."""

    knowledge_dir: Path = Path("./knowledge")
    # Sent as a bearer token when settings.yaml sets offerings_url.
    offerings_api_token: SecretStr | None = None

    # Knowledge from a GitHub repo (BW-111): with a repo set, the folder above follows the
    # files in `knowledge_path` on `knowledge_branch`, read through GitHub's API with a
    # fine-grained token for that one repo. Unset: the folder is the knowledge, as before.
    knowledge_repo: str | None = None
    knowledge_branch: str = "master"
    knowledge_path: str = "knowledge"
    knowledge_github_token: SecretStr | None = None
    # Signs GitHub's webhook deliveries (BW-112): with it, a push to the base branch syncs at
    # once. The same value goes in the repo's webhook settings.
    knowledge_webhook_secret: SecretStr | None = None

    # Dashboard edits in repo mode are commits on this branch (BW-113), by this identity.
    knowledge_draft_branch: str = "wingman/draft"
    knowledge_commit_name: str = "Wingman"
    knowledge_commit_email: str = "wingman@users.noreply.github.com"
    # Labels for the pull requests Wingman opens on the knowledge repo, comma-separated (BW-115).
    knowledge_pr_labels: str = ""

    @field_validator("knowledge_draft_branch")
    @classmethod
    def _knowledge_draft_branch(cls, value: str) -> str:
        value = value.strip()
        if not value or ".." in value or not re.fullmatch(r"[A-Za-z0-9._/-]+", value):
            raise ValueError("KNOWLEDGE_DRAFT_BRANCH must be a branch name, e.g. wingman/draft")
        return value

    @field_validator("knowledge_webhook_secret", mode="before")
    @classmethod
    def _knowledge_webhook_secret(cls, value: object) -> object:
        return long_secret(value, "KNOWLEDGE_WEBHOOK_SECRET")

    @field_validator("knowledge_repo", "knowledge_github_token", mode="before")
    @classmethod
    def _knowledge_blank_is_unset(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @field_validator("knowledge_repo")
    @classmethod
    def _knowledge_repo(cls, value: str | None) -> str | None:
        if value is not None and not REPO_PATTERN.fullmatch(value):
            raise ValueError("KNOWLEDGE_REPO must be a GitHub repo as owner/name")
        return value

    @field_validator("knowledge_branch")
    @classmethod
    def _knowledge_branch(cls, value: str) -> str:
        value = value.strip()
        if not value or ".." in value or not re.fullmatch(r"[A-Za-z0-9._/-]+", value):
            raise ValueError("KNOWLEDGE_BRANCH must be a branch name, e.g. master")
        return value

    @field_validator("knowledge_path")
    @classmethod
    def _knowledge_path(cls, value: str) -> str:
        value = value.strip().strip("/")
        if ".." in value.split("/") or not re.fullmatch(r"[A-Za-z0-9._/ -]*", value):
            raise ValueError("KNOWLEDGE_PATH must be a folder in the repo, e.g. knowledge")
        return value

    @model_validator(mode="after")
    def _whole_knowledge_repo(self) -> Self:
        if self.knowledge_draft_branch == self.knowledge_branch:
            raise ValueError(
                "KNOWLEDGE_DRAFT_BRANCH must differ from KNOWLEDGE_BRANCH: drafts never go "
                "straight to the base branch"
            )
        if self.knowledge_repo is not None and self.knowledge_github_token is None:
            raise ValueError(
                "KNOWLEDGE_REPO is set but KNOWLEDGE_GITHUB_TOKEN is not. Set a fine-grained "
                "token for that repo, or leave KNOWLEDGE_REPO empty to use the folder alone."
            )
        return self

    @property
    def knowledge_repo_configured(self) -> bool:
        return self.knowledge_repo is not None

    @property
    def knowledge_webhook_configured(self) -> bool:
        """GitHub's webhook is served: a repo to follow and a secret to check deliveries with."""
        return self.knowledge_repo is not None and self.knowledge_webhook_secret is not None


class KnowledgeSettings(KnowledgeFields, BaseSettings):
    """Just the knowledge folder, so `wingman check` runs without the app's secrets."""

    model_config = _ENV

    # How often the base branch is checked for a new commit.
    knowledge_sync_seconds: float = Field(default=300, gt=0)


class TemplatesFields(BaseModel):
    """What reading one business's WhatsApp templates needs (BW-65): only the token and the
    business account id, so a business whose own system sends and receives can set just these."""

    # The token is a permanent system-user token; the business account id is the WhatsApp
    # Business Account that holds the number and its templates.
    whatsapp_access_token: SecretStr | None = None
    whatsapp_business_account_id: str | None = None

    @field_validator("whatsapp_access_token", "whatsapp_business_account_id", mode="before")
    @classmethod
    def _templates_blank_is_unset(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @property
    def templates_configured(self) -> bool:
        """Reading the account's templates: the token and the business account id are set."""
        return (
            self.whatsapp_access_token is not None and self.whatsapp_business_account_id is not None
        )


class TemplatesSettings(TemplatesFields, KnowledgeSettings):
    """The templates' settings, so `wingman templates refresh` runs without the app's other
    secrets."""

    model_config = _ENV

    whatsapp_graph_version: str = DEFAULT_GRAPH_VERSION

    @field_validator("whatsapp_graph_version")
    @classmethod
    def _graph_version(cls, value: str) -> str:
        if not re.fullmatch(r"v\d+\.\d+", value):
            raise ValueError(f"'{value}' is not a Graph API version; use one like v23.0")
        return value


class WorkspaceFields(TemplatesFields, KnowledgeFields):
    """Everything that is one business's own, with the rules between them (BW-120)."""

    # Only the starting values: a model and effort chosen on the Settings page are stored in the
    # database and win over these. Unset, drafts use the cheapest supported model.
    wingman_model: str | None = None
    wingman_effort: Effort = "medium"
    drafter: Literal["claude", "fake"] = "claude"
    # Read here so a key kept only in `.env` reaches the client; unset, the SDK finds its own
    # credentials (an exported ANTHROPIC_API_KEY or other SDK authentication).
    # For the default workspace `.env`'s key is the host's, used by every workspace without one of
    # its own; only a stored one is its own (core/claude_accounts.py).
    anthropic_api_key: SecretStr | None = None
    # The most a workspace may spend in a UTC month on the host's key, in US dollars at list price
    # (BW-125). Unset, no cap; 0, nothing. Never applies to its own key.
    host_key_monthly_cap_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    # The ntfy topic alerts go to (the server, NTFY_URL, is the host's). Anyone who knows it can
    # read them, so it is kept like a secret.
    ntfy_topic: str | None = Field(default=None, repr=False)

    # When a category is offered for automatic sending: at least this many drafts decided by
    # the owner, and at least this share of them sent unedited.
    auto_ready_min_decided: int = Field(default=20, ge=1)
    auto_ready_min_unedited_rate: float = Field(default=0.9, ge=0, le=1)

    # WhatsApp Cloud API: with the token (in TemplatesFields), sending and receiving through a
    # number. All unset: simulator only. The business account id isn't needed to send; it is what
    # templates are read from.
    whatsapp_phone_number_id: str | None = None
    # The webhook: the Meta app's secret signs every delivery (X-Hub-Signature-256); the verify
    # token is the owner's own random value, typed into Meta's webhook settings too. A relay
    # that forwards Meta's payloads signs them with its own secret, set here instead.
    whatsapp_app_secret: SecretStr | None = None
    whatsapp_verify_token: SecretStr | None = None

    # Where replies to leads the business's system passed in are handed for delivery, and the
    # secret that signs each hand-over. Both or neither.
    relay_send_url: str | None = None
    relay_secret: SecretStr | None = None

    # Where events (messages, drafts waiting and decided) are posted, and the secret that signs
    # them. Both or neither; without them no events are written.
    events_url: str | None = None
    events_secret: SecretStr | None = None

    @field_validator("events_url", mode="before")
    @classmethod
    def _events_url(cls, value: object) -> object:
        return http_url(value, "EVENTS_URL")

    @field_validator("events_secret", mode="before")
    @classmethod
    def _events_secret(cls, value: object) -> object:
        return long_secret(value, "EVENTS_SECRET")

    @model_validator(mode="after")
    def _whole_events_configuration(self) -> Self:
        if (self.events_url is None) != (self.events_secret is None):
            missing = "EVENTS_SECRET" if self.events_secret is None else "EVENTS_URL"
            raise ValueError(
                f"Events are half configured: {missing} is not set. Set both EVENTS_URL and "
                "EVENTS_SECRET to send events to your own system, or neither."
            )
        return self

    @property
    def events_configured(self) -> bool:
        return self.events_url is not None and self.events_secret is not None

    @field_validator("relay_send_url", mode="before")
    @classmethod
    def _relay_url(cls, value: object) -> object:
        return http_url(value, "RELAY_SEND_URL")

    @field_validator("relay_secret", mode="before")
    @classmethod
    def _relay_secret(cls, value: object) -> object:
        return long_secret(value, "RELAY_SECRET")

    @model_validator(mode="after")
    def _whole_relay_configuration(self) -> Self:
        if (self.relay_send_url is None) != (self.relay_secret is None):
            missing = "RELAY_SECRET" if self.relay_secret is None else "RELAY_SEND_URL"
            raise ValueError(
                f"The relay is half configured: {missing} is not set. Set both RELAY_SEND_URL "
                "and RELAY_SECRET to hand replies to your own system, or neither."
            )
        return self

    @property
    def relay_configured(self) -> bool:
        return self.relay_send_url is not None and self.relay_secret is not None

    @field_validator(
        "anthropic_api_key",
        "host_key_monthly_cap_usd",
        "whatsapp_phone_number_id",
        "whatsapp_app_secret",
        "whatsapp_verify_token",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @model_validator(mode="after")
    def _whole_whatsapp_configuration(self) -> Self:
        given = {
            "WHATSAPP_ACCESS_TOKEN": self.whatsapp_access_token,
            "WHATSAPP_PHONE_NUMBER_ID": self.whatsapp_phone_number_id,
            "WHATSAPP_APP_SECRET": self.whatsapp_app_secret,
            "WHATSAPP_VERIFY_TOKEN": self.whatsapp_verify_token,
            "WHATSAPP_BUSINESS_ACCOUNT_ID": self.whatsapp_business_account_id,
        }
        if not any(value is not None for value in given.values()):
            return self
        set_names = [name for name, value in given.items() if value is not None]
        if set(set_names) <= set(_TEMPLATES_ONLY):
            if len(set_names) == len(_TEMPLATES_ONLY):
                return self  # reading templates only; no number connected
            missing = [name for name in _TEMPLATES_ONLY if given[name] is None]
            raise ValueError(
                f"WhatsApp is half configured: {set_names[0]} set but {missing[0]} is not. Set "
                f"{' and '.join(_TEMPLATES_ONLY)} to read your templates, and also "
                f"{', '.join(n for n in _WHATSAPP_REQUIRED if n not in _TEMPLATES_ONLY)} to send "
                "and receive through WhatsApp; or leave every WHATSAPP_ setting empty to use the "
                "simulator only."
            )
        missing = [name for name in _WHATSAPP_REQUIRED if given[name] is None]
        if missing:
            set_names = ", ".join(name for name, value in given.items() if value is not None)
            verb = "is" if len(missing) == 1 else "are"
            raise ValueError(
                f"WhatsApp is half configured: {set_names} set but {', '.join(missing)} {verb} "
                f"not. Set all of {', '.join(_WHATSAPP_REQUIRED)} to send and receive through "
                "WhatsApp, or leave every WHATSAPP_ setting empty to use the simulator only."
            )
        return self

    @property
    def whatsapp_configured(self) -> bool:
        """Sending and receiving through WhatsApp: every required setting is there."""
        return all(
            value is not None
            for value in (
                self.whatsapp_access_token,
                self.whatsapp_phone_number_id,
                self.whatsapp_app_secret,
                self.whatsapp_verify_token,
            )
        )

    @field_validator("wingman_model")
    @classmethod
    def _supported_model(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            return None  # `WINGMAN_MODEL=` left blank in .env means "not set"
        if value is not None and supported_model(value) is None:
            names = ", ".join(m.id for m in SUPPORTED_MODELS)
            raise ValueError(f"'{value}' is not a supported model; use one of {names}")
        return value


class ResolvedSettings(WorkspaceFields):
    """One workspace's settings as they apply now: what it stored, and for the default workspace
    `.env`'s values where it stored nothing (`core/workspace_settings.py`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    # Unset for a workspace that has none: never the host's folder.
    knowledge_dir: Path | None = None


class Settings(WorkspaceFields, DatabaseSettings, TemplatesSettings):
    """All of `.env`: the host's settings, and the default workspace's own values."""

    model_config = _ENV

    dashboard_password: SecretStr
    session_secret: SecretStr

    ntfy_url: str | None = None

    public_base_url: str = "http://localhost:8000"
    simulator_enabled: bool = True
    worker_interval_seconds: float = 2.0
    # With offerings_url in settings.yaml: how often the offerings are fetched again, and where
    # the last accepted copy is kept for a start while the API is down.
    offerings_refresh_seconds: float = Field(default=300, gt=0)
    offerings_saved_copy: Path = Path("./data/offerings.json")
    # Where the knowledge folders of workspaces other than the default are (BW-122), each named
    # after its workspace's slug. The default workspace's is KNOWLEDGE_DIR.
    knowledge_root: Path = Path("./knowledge/workspaces")

    # The messaging API for a business's own system: sent as a bearer token. Unset, there is no
    # API at all (its routes answer 404).
    wingman_api_key: SecretStr | None = None

    # The host's key to the admin API (web/admin_api.py, BW-121), which makes, changes and
    # suspends workspaces. Unset, there is no admin API (its routes answer 404).
    wingman_admin_key: SecretStr | None = None

    # Encrypts the secrets workspaces store (core/secrets.py, BW-120): 32 random bytes in base64.
    # Needed once one is stored; Wingman then refuses to start without it.
    wingman_secrets_key: SecretStr | None = None

    # Seconds between passes that post due events.
    events_interval_seconds: float = Field(default=5.0, gt=0)

    @field_validator("wingman_secrets_key", mode="before")
    @classmethod
    def _secrets_key(cls, value: object) -> object:
        if isinstance(value, str):
            # `openssl rand -base64 32` writes + and /, Fernet reads - and _: the same bytes.
            value = value.strip().replace("+", "-").replace("/", "_")
            if not value:
                return None
            try:
                Fernet(value)
            except ValueError:
                raise ValueError(
                    "WINGMAN_SECRETS_KEY must be 32 random bytes in base64, e.g. from "
                    "`openssl rand -base64 32`"
                ) from None
        return value

    @field_validator("wingman_admin_key", mode="before")
    @classmethod
    def _admin_key(cls, value: object) -> object:
        return long_secret(value, "WINGMAN_ADMIN_KEY")

    @model_validator(mode="after")
    def _separate_admin_key(self) -> Self:
        if self.wingman_admin_key is not None and self.wingman_admin_key == self.wingman_api_key:
            raise ValueError(
                "WINGMAN_ADMIN_KEY must differ from WINGMAN_API_KEY: one opens every workspace's "
                "administration, the other only the default workspace"
            )
        return self

    @field_validator("wingman_api_key", mode="before")
    @classmethod
    def _api_key(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return None
            if len(value) < MIN_API_KEY_LENGTH:
                raise ValueError(
                    f"WINGMAN_API_KEY is shorter than {MIN_API_KEY_LENGTH} characters; use a long "
                    "random value, e.g. from `openssl rand -hex 32`"
                )
        return value


def http_url(value: object, name: str) -> object:
    """An http(s) address, stripped; blank is unset (None). Also checks what is sent to
    `PUT /api/integration` (core/integration.py)."""
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        if not re.match(r"https?://[^/\s]+", value):
            raise ValueError(f"{name} must be an http:// or https:// address")
    return value


def long_secret(value: object, name: str) -> object:
    """A secret of at least MIN_API_KEY_LENGTH characters, stripped; blank is unset (None)."""
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        if len(value) < MIN_API_KEY_LENGTH:
            raise ValueError(
                f"{name} is shorter than {MIN_API_KEY_LENGTH} characters; use a long random "
                "value, e.g. from `openssl rand -hex 32`"
            )
    return value


# Anyone holding the key can create leads and close drafts, so a guessable one is refused.
MIN_API_KEY_LENGTH = 32

_WHATSAPP_REQUIRED = (
    "WHATSAPP_ACCESS_TOKEN",
    "WHATSAPP_PHONE_NUMBER_ID",
    "WHATSAPP_APP_SECRET",
    "WHATSAPP_VERIFY_TOKEN",
)
# Enough to read the account's templates without connecting a number.
_TEMPLATES_ONLY = ("WHATSAPP_ACCESS_TOKEN", "WHATSAPP_BUSINESS_ACCOUNT_ID")


def get_settings() -> Settings:
    """Build settings fresh on every call (no caching), so changes to the environment apply."""
    return Settings()


def get_knowledge_dir() -> Path:
    """The knowledge folder from the environment or `.env`, without requiring any secrets."""
    return KnowledgeSettings().knowledge_dir
