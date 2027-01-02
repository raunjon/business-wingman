"""The dashboard web app: login, a phone-friendly layout and a health check.

Pages are server-rendered with Jinja; htmx (vendored in ``static/``) adds partial
updates where a page needs them. Every route except ``/healthz``, ``/login``,
``/static``, Meta's ``/webhooks/whatsapp``, GitHub's ``/webhooks/github`` and the API
(``/api/``, which needs an API key instead) needs a logged-in session.
"""

import hashlib
import logging
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import anthropic
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from wingman_leads.assistant.claude import ClaudeClient
from wingman_leads.assistant.drafter import ClaudeDrafter, Drafter, FakeDrafter
from wingman_leads.assistant.models import DraftingChoice
from wingman_leads.channels.base import Channel
from wingman_leads.channels.relay import RelayChannel
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.channels.whatsapp_cloud import WhatsAppCloudChannel
from wingman_leads.channels.whatsapp_templates import MetaTemplates
from wingman_leads.core.changes import ChangeFeed
from wingman_leads.core.claude_accounts import WorkspaceAccount, digest, own_key
from wingman_leads.core.drafting import current_choice
from wingman_leads.core.event_sender import EventSender, EventThread
from wingman_leads.core.integration import Integration
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.core.opening import ClaudeOpener, FakeOpener, OpeningWriter
from wingman_leads.core.worker import WorkerThread
from wingman_leads.core.workspace_settings import WorkspaceSettings
from wingman_leads.db.base import make_engine, make_session_factory, utcnow
from wingman_leads.db.models import Draft, Workspace
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.db.workspaces import active, active_ids
from wingman_leads.knowledge.drafts import DraftStore, leave_repo, repo_source
from wingman_leads.knowledge.github import Author, GitHubClient
from wingman_leads.knowledge.holder import (
    KnowledgeHolder,
    KnowledgeRepo,
    RefreshThread,
    SyncThread,
)
from wingman_leads.knowledge.models import BusinessSettings, Knowledge, KnowledgeError
from wingman_leads.knowledge.offerings_api import OfferingsApi, api_token
from wingman_leads.knowledge.sent_offerings import SentOfferingsStore
from wingman_leads.knowledge.templates_refresh import TemplateSource
from wingman_leads.knowledge.versions import VersionLog
from wingman_leads.knowledge.workspaces import EachWorkspace, Holders, KnowledgeNotReady
from wingman_leads.notify.base import Notifier, NullNotifier
from wingman_leads.notify.ntfy import NtfyNotifier
from wingman_leads.settings import KnowledgeFields, ResolvedSettings, Settings
from wingman_leads.web import (
    api,
    auth,
    brief_page,
    conversion_page,
    dashboard,
    events,
    github_webhook,
    knowledge_page,
    leads_page,
    overview_page,
    page_workspace,
    settings_page,
    setup_page,
    simulator,
    template_drafts,
    template_page,
    webhooks,
    workspaces_page,
)
from wingman_leads.web.workspace_parts import Parts, TaggedNotifier, WorkspaceParts

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent
SESSION_COOKIE = "wingman_session"
# The settings a workspace's knowledge holder is built from. The webhook's secret isn't one: it is
# read on each delivery.
KNOWLEDGE_SOURCE = frozenset(KnowledgeFields.model_fields) - {"knowledge_webhook_secret"}


@dataclass
class AppDeps:
    """What the web app needs. Read a part from here each time it is used, never keep one: those
    built from the workspace's settings are replaced when they change (`_follow_settings`).

    `core`, `templates_source` and `notifier` are the default workspace's; for any workspace's,
    ask `core_for`, `templates_source_for` and `notifier_for` (BW-123). So are `claude`, `drafter`
    and `opener`; for any workspace's, ask `claude_for`, `drafter_for` and `opener_for` (BW-125)."""

    # The host's settings. A business's own are `resolved`.
    settings: Settings
    holder: KnowledgeHolder
    # Every owner action sends through the core, never a channel directly.
    core: MessagingCore
    session_factory: sessionmaker[Session]
    # Used by the simulator's "run due now" and the background worker.
    drafter: Drafter
    notifier: Notifier
    # "Now" for the reply window and waiting times; tests move it.
    clock: Callable[[], datetime] = field(default=utcnow)
    # Wakes open pages' event streams after every commit that wrote something (BW-55).
    changes: ChangeFeed = field(default_factory=ChangeFeed)
    # Reads the WhatsApp account's templates (BW-65); None without the token and business account.
    templates_source: TemplateSource | None = None
    # The default workspace's Claude client (BW-68); None when its drafting is faked.
    claude: Any = None
    # The client on the host's key (`.env`'s), for every workspace without a key of its own
    # (BW-125). None until one needs it: then `make_host_claude` makes it, so a host without
    # working credentials stops nobody who has their own, or whose drafting is faked. With
    # neither (DRAFTER=fake there), the default's is used, when it is on that key.
    host_claude: Any = None
    make_host_claude: Callable[[], Any] | None = None
    # Writes the brief's suggested opening line (BW-80).
    opener: OpeningWriter = field(default_factory=FakeOpener)
    # Where relay replies and events go (BW-129), read by the relay channel, the event sender
    # and the events hook. None: one is made from the settings, which only the API and the event
    # sender then see.
    integration: Integration | None = None
    # Each workspace's own settings (BW-120). None: made from `settings`.
    workspace_settings: WorkspaceSettings | None = None
    # Every workspace's knowledge (BW-122): the default's is `holder`, another's is built from its
    # own settings when first used. None: made here.
    holders: Holders | None = None

    def __post_init__(self) -> None:
        if self.workspace_settings is None:
            self.workspace_settings = WorkspaceSettings(self.settings)
        if self.integration is None:
            self.integration = Integration(self.workspace_settings)
        # Clients on other workspaces' own keys, kept while the key stays the same.
        self._own_clients: dict[int, tuple[str, Any]] = {}
        self._clients_lock = threading.Lock()
        self.parts = WorkspaceParts(lambda workspace_id: make_parts(self, workspace_id))
        self.workspace_settings.on_change(self.parts.changed)
        if self.holders is None:
            self.holders = Holders(
                lambda: self.holder,
                lambda id, old: make_workspace_holder(self, id, old),
                active=self.workspace_active,
            )
            self.workspace_settings.on_change(self._knowledge_changed)

    def _knowledge_changed(self, workspace_id: int, names: frozenset[str]) -> None:
        # The default workspace's holder is replaced by `_follow_settings`.
        if workspace_id != DEFAULT_WORKSPACE_ID and names & KNOWLEDGE_SOURCE:
            self.holders.drop(workspace_id)

    @property
    def resolved(self) -> ResolvedSettings:
        """The default workspace's settings now; see `resolved_for` for any workspace's."""
        return self.workspace_settings.current()

    def resolved_for(self, workspace_id: int) -> ResolvedSettings:
        """A workspace's settings now."""
        if workspace_id == DEFAULT_WORKSPACE_ID:
            return self.resolved
        with self.session_factory() as session:
            return self.workspace_settings.resolve(session, workspace_id)

    def core_for(self, workspace_id: int) -> MessagingCore:
        """What the workspace's messages go through: its own channels, and only its leads."""
        if workspace_id == DEFAULT_WORKSPACE_ID:
            return self.core
        return self.parts.get(workspace_id).core

    def templates_source_for(self, workspace_id: int) -> TemplateSource | None:
        """The reader of the workspace's own WhatsApp business account; None when not set."""
        if workspace_id == DEFAULT_WORKSPACE_ID:
            return self.templates_source
        return self.parts.get(workspace_id).templates_source

    def notifier_for(self, workspace_id: int) -> Notifier:
        """Where the workspace's alerts go."""
        if workspace_id == DEFAULT_WORKSPACE_ID:
            return self.notifier
        return self.parts.get(workspace_id).notifier

    def drafter_for(self, workspace_id: int) -> Drafter:
        """What writes the workspace's drafts: Claude, on the key `claude_for` gives, with the
        model and effort the workspace chose."""
        if workspace_id == DEFAULT_WORKSPACE_ID:
            return self.drafter
        client = self.claude_for(workspace_id)
        if client is None:
            # With no Claude in the whole process, what the process drafts with instead.
            return self.drafter if self.claude is None else FakeDrafter([])
        return ClaudeDrafter(client, self._choice(workspace_id))

    def opener_for(self, workspace_id: int) -> OpeningWriter:
        """What writes the workspace's opening lines; see `drafter_for`."""
        if workspace_id == DEFAULT_WORKSPACE_ID:
            return self.opener
        client = self.claude_for(workspace_id)
        if client is None:
            return self.opener if self.claude is None else FakeOpener()
        return ClaudeOpener(client, self._choice(workspace_id))

    def _choice(self, workspace_id: int) -> Callable[[], DraftingChoice]:
        def choice() -> DraftingChoice:
            # Read for every draft, so a choice just saved applies to the next one.
            with self.session_factory() as session:
                ours = self.workspace_settings.resolve(session, workspace_id)
                return current_choice(session, ours, workspace_id)

        return choice

    def claude_for(self, workspace_id: int) -> ClaudeClient | None:
        """The workspace's Claude client now (BW-125): on its own key when it has one, else on the
        host's, never on another workspace's. None when its drafting is faked or the host has no
        Claude. Ask again for each piece of work, and call `check()` first."""
        if workspace_id == DEFAULT_WORKSPACE_ID:
            if self.claude is None or isinstance(self.claude, ClaudeClient):
                return self.claude
            return ClaudeClient(self.claude, "host", self.account_for(workspace_id))
        with self.session_factory() as session:
            if self.workspace_settings.resolve(session, workspace_id).drafter == "fake":
                return None
            key, _ = own_key(self.workspace_settings, session, workspace_id)
        if key is not None:
            client = self._own_client(workspace_id, key)
            return ClaudeClient(client, "own", self.account_for(workspace_id, key))
        host = self._host_client()
        if host is None:
            return None
        return ClaudeClient(host, "host", self.account_for(workspace_id))

    def _host_client(self) -> Any:
        with self._clients_lock:
            if self.host_claude is None and self.make_host_claude is not None:
                self.host_claude = self.make_host_claude()
        if self.host_claude is not None:
            return self.host_claude
        if isinstance(self.claude, ClaudeClient):
            return self.claude.inner if self.claude.paid_by == "host" else None
        return self.claude

    def _own_client(self, workspace_id: int, key: SecretStr) -> Any:
        with self._clients_lock:
            kept = self._own_clients.get(workspace_id)
            if kept is None or kept[0] != digest(key):
                kept = self._own_clients[workspace_id] = (digest(key), make_claude(key))
            return kept[1]

    def account_for(self, workspace_id: int, key: SecretStr | None = None) -> WorkspaceAccount:
        """The cap and key status of the workspace's calls; `key`: its own, when it pays."""
        return WorkspaceAccount(
            workspace_id=workspace_id,
            sessions=self.session_factory,
            settings=self.workspace_settings,
            notifier=lambda: self.notifier_for(workspace_id),
            clock=lambda: self.clock(),
            base_url=self.settings.public_base_url,
            key=key,
        )

    def workspace_active(self, workspace_id: int) -> bool:
        """Whether the workspace is active now, read from the database: its knowledge refresh and
        sync skip a pass while the host has it suspended, a webhook's wake included (BW-124)."""
        with self.session_factory() as session:
            return active(session, workspace_id)

    def default_active(self) -> bool:
        """`workspace_active` for the default workspace, whose threads are the app's own."""
        return self.workspace_active(DEFAULT_WORKSPACE_ID)

    def others(self) -> list[int]:
        """The active workspaces but the default, whose refresh and sync have threads of their
        own."""
        with self.session_factory() as session:
            return [id for id in active_ids(session) if id != DEFAULT_WORKSPACE_ID]

    def holder_for(self, workspace_id: int) -> KnowledgeHolder | None:
        """The workspace's knowledge (BW-122), or None while it isn't ready: what needs it waits
        or is skipped, and the rest of the work goes on."""
        try:
            return self.holders.get(workspace_id)
        except KnowledgeNotReady:
            return None

    def knowledge_for(self, workspace_id: int) -> Knowledge | None:
        """The workspace's knowledge as it is live now, or None (see `holder_for`)."""
        holder = self.holder_for(workspace_id)
        return None if holder is None else holder.current


def build_deps(
    settings: Settings,
    holder: KnowledgeHolder | None = None,
    workspace_settings: WorkspaceSettings | None = None,
) -> AppDeps:
    """Everything a running Wingman needs, from its settings. Loading the knowledge raises
    ``KnowledgeError`` if the folder has problems; pass an already loaded ``holder`` to skip."""
    # Both loaded from the database by `create_app`, once the tables exist.
    if workspace_settings is None:
        workspace_settings = WorkspaceSettings(settings)
    integration = Integration(workspace_settings)
    ours = workspace_settings.current()
    session_factory = make_session_factory(
        make_engine(settings.database_url), events=integration.events_enabled
    )
    holder = holder if holder is not None else make_holder(settings, ours, session_factory)
    core = MessagingCore(
        make_channels(settings, ours, integration, DEFAULT_WORKSPACE_ID),
        # Through `deps`: the holder is replaced when the knowledge's settings change.
        lambda: deps.holder.current.settings.debounce_seconds,
    )
    deps = AppDeps(
        settings=settings,
        holder=holder,
        core=core,
        session_factory=session_factory,
        drafter=FakeDrafter([]),
        notifier=_make_notifier(settings, ours.ntfy_topic),
        templates_source=make_templates_source(settings, ours),
        make_host_claude=None
        if settings.drafter == "fake"
        else lambda: _make_host_claude(settings),
        integration=integration,
        workspace_settings=workspace_settings,
    )
    _use_claude(deps)
    _follow_settings(deps)
    return deps


def make_claude(key: SecretStr | None) -> anthropic.Anthropic:
    """A client on `key`; with None, the SDK finds its own credentials."""
    return anthropic.Anthropic(api_key=key.get_secret_value()) if key else anthropic.Anthropic()


def _make_host_claude(settings: Settings) -> anthropic.Anthropic:
    """The client on the host's key. The one place that reads this setting from the host's: the key
    in `.env` is the host's, where the resolved one can be the default workspace's own."""
    return make_claude(settings.anthropic_api_key)


def _use_claude(deps: AppDeps) -> None:
    """The default workspace's Claude client (None when its drafting is faked), and the drafter and
    opener on it, from its settings now: its own key when one is stored, else `.env`'s (the
    host's)."""
    ours = deps.resolved
    if ours.drafter == "fake":
        deps.claude, deps.drafter, deps.opener = None, FakeDrafter([]), FakeOpener()
        return
    if "anthropic_api_key" in deps.workspace_settings.stored_names:
        key = ours.anthropic_api_key
        account = deps.account_for(DEFAULT_WORKSPACE_ID, key)
        client = ClaudeClient(make_claude(key), "own", account)
    else:
        host = deps._host_client() or _make_host_claude(deps.settings)
        client = ClaudeClient(host, "host", deps.account_for(DEFAULT_WORKSPACE_ID))
    choice = deps._choice(DEFAULT_WORKSPACE_ID)
    deps.claude = client
    deps.drafter, deps.opener = ClaudeDrafter(client, choice), ClaudeOpener(client, choice)


def _make_notifier(settings: Settings, topic: str | None) -> Notifier:
    if settings.ntfy_url and topic:
        return NtfyNotifier(settings.ntfy_url, topic, httpx.Client())
    return NullNotifier()


def _follow_settings(deps: AppDeps) -> None:
    """Rebuild what `build_deps` made from the default workspace's settings when they change
    (BW-120); another workspace's are rebuilt by `WorkspaceParts`. What a request or pass already
    holds finishes with the old part.

    The relay's and events' targets need nothing here: `Integration` reads them on each use."""

    def on(names: set[str], rebuild: Callable[[], None]) -> None:
        def changed(workspace_id: int, changes: frozenset[str]) -> None:
            if workspace_id == DEFAULT_WORKSPACE_ID and changes & names:
                rebuild()

        deps.workspace_settings.on_change(changed)

    def notifier() -> None:
        deps.notifier = _make_notifier(deps.settings, deps.resolved.ntfy_topic)

    def whatsapp() -> None:
        deps.core.channels = make_channels(
            deps.settings, deps.resolved, deps.integration, DEFAULT_WORKSPACE_ID
        )
        deps.templates_source = make_templates_source(deps.settings, deps.resolved)

    def knowledge() -> None:
        replace_default_holder(deps)

    on({"anthropic_api_key", "drafter"}, lambda: _use_claude(deps))
    on({"ntfy_topic"}, notifier)
    on({n for n in ResolvedSettings.model_fields if n.startswith("whatsapp_")}, whatsapp)
    on(set(KNOWLEDGE_SOURCE), knowledge)


def make_parts(deps: AppDeps, workspace_id: int) -> Parts:
    """Another workspace's channels, templates and alerts, from its own settings and nothing of the
    default workspace's (BW-123). Alerts it has no topic for go to the host's (`.env`'s), tagged
    with its name."""
    with deps.session_factory() as session:
        name = session.scalar(select(Workspace.name).where(Workspace.id == workspace_id))
        ours = deps.workspace_settings.resolve(session, workspace_id)
    settings = deps.settings

    def debounce() -> int:
        k = deps.knowledge_for(workspace_id)
        fields = BusinessSettings.model_fields
        return k.settings.debounce_seconds if k else fields["debounce_seconds"].default

    if ours.ntfy_topic:
        notifier = _make_notifier(settings, ours.ntfy_topic)
    else:
        shared = _make_notifier(settings, settings.ntfy_topic)
        notifier = TaggedNotifier(shared, name or f"workspace {workspace_id}")
    channels = make_channels(settings, ours, deps.integration, workspace_id)
    return Parts(
        core=MessagingCore(channels, debounce, workspace_id),
        templates_source=make_templates_source(settings, ours),
        notifier=notifier,
    )


def make_templates_source(settings: Settings, ours: ResolvedSettings) -> TemplateSource | None:
    """The account's templates through the Graph API, when the token and business account id are
    set (with or without a connected number)."""
    if not ours.templates_configured:
        return None
    return MetaTemplates(
        ours.whatsapp_access_token.get_secret_value(),
        ours.whatsapp_business_account_id,
        version=settings.whatsapp_graph_version,
        client=httpx.Client(),
    )


def make_channels(
    settings: Settings, ours: ResolvedSettings, integration: Integration, workspace_id: int
) -> dict[str, Channel]:
    """The channels of the workspace whose settings are `ours`: the simulator and the
    relay (leads passed in through the messaging API) always; the WhatsApp Cloud API when its
    token and phone number id are set. The relay's address and
    secret are read from `integration` on each send (BW-129)."""
    relay = RelayChannel(client=httpx.Client(), target=lambda: integration.relay(workspace_id))
    channels: dict[str, Channel] = {"simulator": SimulatorChannel(), "relay": relay}
    if ours.whatsapp_configured:
        channels["whatsapp_cloud"] = WhatsAppCloudChannel(
            ours.whatsapp_access_token.get_secret_value(),
            ours.whatsapp_phone_number_id,
            version=settings.whatsapp_graph_version,
            client=httpx.Client(),
        )
    return channels


def make_holder(
    settings: Settings,
    ours: ResolvedSettings,
    session_factory: sessionmaker[Session] | None = None,
) -> KnowledgeHolder:
    """Load the knowledge, with the offerings the business's own system sent (kept in the
    database, which must be migrated), else fetching them if settings.yaml sets offerings_url.
    Raises ``KnowledgeError`` if the folder (or the API with no saved copy) has problems."""
    api = OfferingsApi(
        token=api_token(ours.offerings_api_token), saved_copy=settings.offerings_saved_copy
    )
    if session_factory is None:
        # Only read here; `create_app` writes through the app's own sessions (events on or off).
        session_factory = make_session_factory(make_engine(settings.database_url))
    return KnowledgeHolder(
        ours.knowledge_dir,
        api,
        knowledge_repo(ours),
        sent=SentOfferingsStore(session_factory),
    )


def make_workspace_holder(
    deps: AppDeps, workspace_id: int, old: KnowledgeHolder | None = None
) -> KnowledgeHolder:
    """Another workspace's knowledge, from its own settings and nothing of the host's (BW-122):
    its folder is `<KNOWLEDGE_ROOT>/<slug>`, filled from its repo when it has one, and its last
    fetched offerings are kept beside the default workspace's copy, in a file of its own. `old` is
    the holder it replaces. Raises `KnowledgeError`."""
    with deps.session_factory() as session:
        slug = session.scalar(select(Workspace.slug).where(Workspace.id == workspace_id))
        ours = deps.workspace_settings.resolve(session, workspace_id)
    if slug is None:
        raise KnowledgeError(["there is no such workspace"])
    folder = workspace_folder(deps.settings, slug)
    if ours.knowledge_repo_configured:
        folder.mkdir(parents=True, exist_ok=True)
    on = _events_on(deps, workspace_id)
    if old is not None and _source_of(old) != _source(ours):
        _leave_repo(deps, workspace_id, on)
    copy = deps.settings.offerings_saved_copy
    holder = KnowledgeHolder(
        folder,
        OfferingsApi(
            token=api_token(ours.offerings_api_token),
            saved_copy=copy.with_name(f"{copy.stem}.{slug}{copy.suffix}"),
        ),
        knowledge_repo(ours),
        sent=SentOfferingsStore(deps.session_factory, workspace_id, on),
    )
    _keep_records(deps, holder, workspace_id, ours, old)
    return holder


def sync_repo(deps: AppDeps, workspace_id: int) -> None:
    """Check the workspace's repo for a new commit, if its knowledge comes from one."""
    if deps.resolved_for(workspace_id).knowledge_repo_configured:
        deps.holders.sync_soon(workspace_id)


def workspace_folder(settings: Settings, slug: str) -> Path:
    """The knowledge folder of a workspace other than the default, whose own is KNOWLEDGE_DIR."""
    return settings.knowledge_root / slug


def replace_default_holder(deps: AppDeps) -> None:
    """The default workspace's knowledge settings changed (BW-122): load the knowledge again from
    them and use it from now on. When it doesn't load, the holder there was stays, as a failed
    Reload leaves the live version."""
    ours, old = deps.resolved, deps.holder
    try:
        if ours.knowledge_repo_configured:
            ours.knowledge_dir.mkdir(parents=True, exist_ok=True)
        # Nothing of the old one's may land in the folder or the records while the new one loads.
        with old.paused():
            holder = make_holder(deps.settings, ours, deps.session_factory)
            old.retire()
            try:
                if _source_of(old) != _source(ours):
                    _leave_repo(deps, DEFAULT_WORKSPACE_ID, None)
                _keep_records(deps, holder, DEFAULT_WORKSPACE_ID, ours, old)
            finally:
                deps.holder = holder  # whatever failed, never left with the retired one
    except KnowledgeError as exc:
        log.error(
            "the knowledge's new settings can't be used, so version %s stays live: %s",
            old.current.version,
            "; ".join(exc.errors),
        )
        return
    log.info("knowledge loaded with its new settings: version %s is live", holder.current.version)


def _source_of(holder: KnowledgeHolder) -> tuple[str, str, str] | None:
    repo = holder.repo
    return repo_source(repo.name, repo.branch, repo.path) if repo is not None else None


def _source(ours: ResolvedSettings) -> tuple[str, str, str] | None:
    return repo_source(ours.knowledge_repo, ours.knowledge_branch, ours.knowledge_path)


def _leave_repo(deps: AppDeps, workspace_id: int, on: Callable[[Session], bool] | None) -> None:
    with deps.session_factory() as session:
        leave_repo(session, workspace_id, deps.clock(), on)
        session.commit()


def _events_on(deps: AppDeps, workspace_id: int) -> Callable[[Session], bool] | None:
    """Whether the workspace's knowledge events have somewhere to go, set over the API or in its
    settings (`Integration.events_enabled`); None for the default, whose sessions say
    (`core/events.py`)."""
    if workspace_id == DEFAULT_WORKSPACE_ID:
        return None
    integration = deps.integration
    return lambda session: integration.events_enabled(workspace_id, session)


def _keep_records(
    deps: AppDeps,
    holder: KnowledgeHolder,
    workspace_id: int,
    ours: ResolvedSettings,
    old: KnowledgeHolder | None = None,
) -> None:
    """Keep the workspace's versions, sent offerings and, in repo mode, its draft in the
    database. `old`: the holder this one replaces."""
    on = _events_on(deps, workspace_id)
    # Each set of knowledge files that goes live is kept, so it can be seen and restored.
    holder.keep_versions(
        VersionLog(deps.session_factory, workspace_id, on),
        replaces=old.current.version if old is not None else None,
    )
    # Offerings sent over the API (BW-130) are kept in the database, through the app's sessions
    # so their `knowledge.changed` is written whenever events are on (BW-129 can switch them on
    # at any time). A holder built without a store (a test's) reads the kept list here.
    holder.keep_sent(SentOfferingsStore(deps.session_factory, workspace_id, on))
    if holder.repo is not None:
        # In repo mode the owner's edits go to a draft branch, not live (BW-113).
        holder.keep_drafts(
            make_draft_store(deps.settings, ours, holder, deps.session_factory, workspace_id, on)
        )


def make_draft_store(
    settings: Settings,
    ours: ResolvedSettings,
    holder: KnowledgeHolder,
    session_factory: sessionmaker[Session],
    workspace_id: int = DEFAULT_WORKSPACE_ID,
    events_on: Callable[[Session], bool] | None = None,
) -> DraftStore:
    """The owner's draft and Wingman's own pull requests, in repo mode (BW-113, BW-115, BW-116);
    the app and the CLI build it the same way."""
    return DraftStore(
        holder,
        session_factory,
        holder.repo.reader,
        branch=ours.knowledge_draft_branch,
        folder=holder.repo.path,
        author=Author(ours.knowledge_commit_name, ours.knowledge_commit_email),
        base_branch=holder.repo.branch,
        labels=[x.strip() for x in ours.knowledge_pr_labels.split(",")],
        link=settings.public_base_url,
        workspace_id=workspace_id,
        events_on=events_on,
    )


def knowledge_repo(ours: ResolvedSettings) -> KnowledgeRepo | None:
    """Where the knowledge comes from in repo mode (BW-111); None without KNOWLEDGE_REPO."""
    if not ours.knowledge_repo_configured:
        return None
    reader = GitHubClient(ours.knowledge_repo, ours.knowledge_github_token.get_secret_value())
    return KnowledgeRepo(reader, ours.knowledge_branch, ours.knowledge_path)


def create_app(deps: AppDeps, *, start_worker: bool = True) -> FastAPI:
    """Build the app. With ``start_worker``, a background worker drafts due leads from startup
    until shutdown, a pass every ``WORKER_INTERVAL_SECONDS``, offerings served from an API are
    fetched again every ``OFFERINGS_REFRESH_SECONDS`` and repos are checked every
    ``KNOWLEDGE_SYNC_SECONDS``, for every active workspace (BW-124)."""
    session_secret = deps.settings.session_secret.get_secret_value()
    # A blank key is public knowledge: anyone could sign {"logged_in": true} and skip login.
    if not session_secret.strip():
        raise ValueError("SESSION_SECRET is empty; set it to a long random value")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        worker = refresher = sender = syncer = None
        others: list[EachWorkspace] = []
        if start_worker:
            # Always running: with no events URL a pass sends nothing, and one set over the API
            # is used from the next pass.
            sender = EventThread(
                EventSender(client=httpx.Client(), target=integration.events),
                deps.session_factory,
                deps.clock,
                deps.settings.events_interval_seconds,
            )
            sender.start()
        if start_worker:
            worker = WorkerThread(deps, interval=deps.settings.worker_interval_seconds)
            worker.start()
            # Only refetches when settings.yaml sets offerings_url; otherwise each pass is a no-op.
            refresher = RefreshThread(
                lambda: deps.holder,
                deps.settings.offerings_refresh_seconds,
                running=deps.default_active,
            )
            refresher.start()
            # Checks the repo's base branch for a new commit (BW-111), and syncs soon after
            # GitHub's webhook wakes it (BW-112). With no repo, each pass is a no-op.
            syncer = app.state.knowledge_syncer
            syncer.start()
            others = [
                EachWorkspace(
                    "wingman-offerings",
                    deps.settings.offerings_refresh_seconds,
                    deps.others,
                    deps.holders.refresh,
                ),
                EachWorkspace(
                    "wingman-knowledge-sync",
                    deps.settings.knowledge_sync_seconds,
                    deps.others,
                    lambda workspace_id: sync_repo(deps, workspace_id),
                ),
            ]
            for thread in others:
                thread.start()
        app.state.worker = worker
        try:
            yield
        finally:
            if sender is not None:
                sender.stop()
            if refresher is not None:
                refresher.stop()
            if syncer is not None:
                syncer.stop()
            for thread in others:
                thread.stop()
            deps.holders.stop()
            if worker is not None:
                worker.stop()

    # Raises when a stored secret can't be read (no WINGMAN_SECRETS_KEY, or another one).
    deps.workspace_settings.load(deps.session_factory)
    integration = deps.integration.load(deps.session_factory)
    _keep_records(deps, deps.holder, DEFAULT_WORKSPACE_ID, deps.resolved)

    app = FastAPI(
        title="Wingman", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.state.deps = deps
    app.state.integration = integration
    # The default workspace's; another's is `Holders.sync_soon`.
    app.state.knowledge_syncer = SyncThread(
        lambda: deps.holder, deps.settings.knowledge_sync_seconds, running=deps.default_active
    )
    # The last signed delivery from GitHub's webhook, for the Knowledge page: the default
    # workspace's, and the others' by id.
    app.state.github_delivery = None
    app.state.github_deliveries = {}
    app.state.setup_runners = setup_page.SetupRunners()
    # The default workspace's.
    app.state.setup_runner = app.state.setup_runners.of(DEFAULT_WORKSPACE_ID)
    deps.changes.watch(deps.session_factory)
    app.state.stream_timing = events.StreamTiming()
    app.state.templates = Jinja2Templates(directory=WEB_DIR / "templates")
    app.state.templates.env.globals["waiting_count"] = _waiting_count
    app.state.templates.env.globals["default_live_url"] = dashboard.default_live_url
    app.state.templates.env.globals.update(page_workspace.TEMPLATE_GLOBALS)
    # Changes with the stylesheet, so a browser holding an old copy fetches the new one.
    app.state.templates.env.globals["static_version"] = hashlib.sha256(
        (WEB_DIR / "static" / "app.css").read_bytes()
    ).hexdigest()[:10]

    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret,
        session_cookie=SESSION_COOKIE,
        same_site="lax",
        https_only=deps.settings.public_base_url.startswith("https://"),
    )
    app.add_exception_handler(auth.LoginRequired, _to_login)
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True, "knowledge_version": deps.holder.current.version}

    app.include_router(auth.router)
    # Which workspace every page below is about (BW-126), and the page that manages them.
    app.include_router(page_workspace.router)
    app.include_router(workspaces_page.router)
    app.include_router(dashboard.router)
    app.include_router(events.router)
    app.include_router(leads_page.router)
    app.include_router(brief_page.router)
    app.include_router(template_page.router)
    app.include_router(conversion_page.router)
    app.include_router(overview_page.router)
    app.include_router(settings_page.router)
    app.include_router(knowledge_page.router)
    app.include_router(setup_page.router)
    app.include_router(template_drafts.router)
    # GitHub's webhook for the knowledge repo (BW-112): public, signed, and 404 without a repo
    # and its webhook secret.
    app.include_router(github_webhook.router)
    # Meta's webhook, one path a workspace (BW-123): public (Meta has no session), and 404 until
    # the workspace's WhatsApp is set up. Both check
    # on each delivery, as the settings can change while Wingman runs (BW-120).
    app.include_router(webhooks.router)
    # The API for a business's own system: API keys, never a login (BW-84).
    api.install(app)
    page_workspace.install(app)
    # Switched off, the simulator's routes don't exist at all (404), not just hidden.
    if deps.settings.simulator_enabled:
        app.include_router(simulator.router)
    return app


def _waiting_count(request: Request) -> int:
    """Drafts waiting for the owner in the workspace shown, for the Queue link in every page's
    navigation."""
    with request.app.state.deps.session_factory() as session:
        return session.scalar(
            for_workspace(select(func.count()), Draft, page_workspace.workspace_of(request))
            .select_from(Draft)
            .where(Draft.status == "pending")
        )


def _to_login(request: Request, exc: auth.LoginRequired) -> Response:
    # htmx follows a plain redirect inside the swapped fragment, which would put the login
    # page inside a card; HX-Redirect makes it load the login page as a whole page.
    if request.headers.get("HX-Request"):
        return Response(status_code=401, headers={"HX-Redirect": "/login"})
    return RedirectResponse("/login", status_code=303)
