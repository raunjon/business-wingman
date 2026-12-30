"""The dashboard web app: login, a phone-friendly layout and a health check.

Pages are server-rendered with Jinja; htmx (vendored in ``static/``) adds partial
updates where a page needs them. Every route except ``/healthz``, ``/login``,
``/static``, Meta's ``/webhooks/whatsapp``, GitHub's ``/webhooks/github`` and the API
(``/api/``, which needs an API key instead) needs a logged-in session.
"""

import hashlib
import logging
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
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from wingman_leads.assistant.drafter import ClaudeDrafter, Drafter, FakeDrafter
from wingman_leads.assistant.models import DraftingChoice
from wingman_leads.channels.base import Channel
from wingman_leads.channels.relay import RelayChannel
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.channels.whatsapp_cloud import WhatsAppCloudChannel
from wingman_leads.channels.whatsapp_templates import MetaTemplates
from wingman_leads.core.changes import ChangeFeed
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
from wingman_leads.knowledge.drafts import DraftStore
from wingman_leads.knowledge.github import Author, GitHubClient
from wingman_leads.knowledge.holder import (
    KnowledgeHolder,
    KnowledgeRepo,
    RefreshThread,
    SyncThread,
)
from wingman_leads.knowledge.models import BusinessSettings, Knowledge
from wingman_leads.knowledge.offerings_api import OfferingsApi, api_token
from wingman_leads.knowledge.sent_offerings import SentOfferingsStore
from wingman_leads.knowledge.templates_refresh import TemplateSource
from wingman_leads.knowledge.versions import VersionLog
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
    settings_page,
    setup_page,
    simulator,
    template_drafts,
    template_page,
    webhooks,
)
from wingman_leads.web.workspace_parts import Parts, TaggedNotifier, WorkspaceParts

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent
SESSION_COOKIE = "wingman_session"


@dataclass
class AppDeps:
    """What the web app needs. Read a part from here each time it is used, never keep one: those
    built from the workspace's settings are replaced when they change (`_follow_settings`).

    `core`, `templates_source` and `notifier` are the default workspace's; for any workspace's,
    ask `core_for`, `templates_source_for` and `notifier_for` (BW-123)."""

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
    # The Claude client the Setup page's runs use (BW-68); None when drafting is faked.
    claude: Any = None
    # Writes the brief's suggested opening line (BW-80).
    opener: OpeningWriter = field(default_factory=FakeOpener)
    # Where relay replies and events go (BW-129), read by the relay channel, the event sender
    # and the events hook. None: one is made from the settings, which only the API and the event
    # sender then see.
    integration: Integration | None = None
    # Each workspace's own settings (BW-120). None: made from `settings`.
    workspace_settings: WorkspaceSettings | None = None

    def __post_init__(self) -> None:
        if self.workspace_settings is None:
            self.workspace_settings = WorkspaceSettings(self.settings)
        if self.integration is None:
            self.integration = Integration(self.workspace_settings)
        self.parts = WorkspaceParts(lambda workspace_id: make_parts(self, workspace_id))
        self.workspace_settings.on_change(self.parts.changed)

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

    def holder_for(self, workspace_id: int) -> KnowledgeHolder | None:
        """The workspace's knowledge; only the default workspace has any until BW-122."""
        return self.holder if workspace_id == DEFAULT_WORKSPACE_ID else None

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
    client, drafter, opener = _make_claude(session_factory, workspace_settings)
    core = MessagingCore(
        make_channels(settings, ours, integration, DEFAULT_WORKSPACE_ID),
        lambda: holder.current.settings.debounce_seconds,
    )
    deps = AppDeps(
        settings=settings,
        holder=holder,
        core=core,
        session_factory=session_factory,
        drafter=drafter,
        notifier=_make_notifier(settings, ours.ntfy_topic),
        templates_source=make_templates_source(settings, ours),
        claude=client,
        opener=opener,
        integration=integration,
        workspace_settings=workspace_settings,
    )
    _follow_settings(deps)
    return deps


def _make_claude(
    session_factory: sessionmaker[Session], workspace_settings: WorkspaceSettings
) -> tuple[Any, Drafter, OpeningWriter]:
    """The Claude client (None when drafting is faked), and the drafter and opener on it."""
    ours = workspace_settings.current()
    if ours.drafter == "fake":
        return None, FakeDrafter([]), FakeOpener()
    key = ours.anthropic_api_key
    client = anthropic.Anthropic(api_key=key.get_secret_value()) if key else anthropic.Anthropic()

    def choice() -> DraftingChoice:
        # Read for every draft, so a choice saved on the Settings page applies to the next one.
        with session_factory() as session:
            return current_choice(session, workspace_settings.current())

    return client, ClaudeDrafter(client, choice), ClaudeOpener(client, choice)


def _make_notifier(settings: Settings, topic: str | None) -> Notifier:
    if settings.ntfy_url and topic:
        return NtfyNotifier(settings.ntfy_url, topic, httpx.Client())
    return NullNotifier()


def _follow_settings(deps: AppDeps) -> None:
    """Rebuild what `build_deps` made from the default workspace's settings when they change
    (BW-120); another workspace's are rebuilt by `WorkspaceParts`. What a request or pass already
    holds finishes with the old part.

    The relay's and events' targets need nothing here: `Integration` reads them on each use. The
    knowledge holder isn't rebuilt yet (BW-122 does that per workspace), so a new knowledge source
    is used from the next start."""

    def on(names: set[str], rebuild: Callable[[], None]) -> None:
        def changed(workspace_id: int, changes: frozenset[str]) -> None:
            if workspace_id == DEFAULT_WORKSPACE_ID and changes & names:
                rebuild()

        deps.workspace_settings.on_change(changed)

    def claude() -> None:
        deps.claude, deps.drafter, deps.opener = _make_claude(
            deps.session_factory, deps.workspace_settings
        )

    def notifier() -> None:
        deps.notifier = _make_notifier(deps.settings, deps.resolved.ntfy_topic)

    def whatsapp() -> None:
        deps.core.channels = make_channels(
            deps.settings, deps.resolved, deps.integration, DEFAULT_WORKSPACE_ID
        )
        deps.templates_source = make_templates_source(deps.settings, deps.resolved)

    def knowledge() -> None:
        log.warning("the knowledge source's settings changed; restart Wingman to use them")

    on({"anthropic_api_key", "drafter"}, claude)
    on({"ntfy_topic"}, notifier)
    on({n for n in ResolvedSettings.model_fields if n.startswith("whatsapp_")}, whatsapp)
    # The webhook's secret is read on each delivery.
    on(set(KnowledgeFields.model_fields) - {"knowledge_webhook_secret"}, knowledge)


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


def make_draft_store(
    settings: Settings,
    ours: ResolvedSettings,
    holder: KnowledgeHolder,
    session_factory: sessionmaker[Session],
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
    )


def knowledge_repo(ours: ResolvedSettings) -> KnowledgeRepo | None:
    """Where the knowledge comes from in repo mode (BW-111); None without KNOWLEDGE_REPO."""
    if not ours.knowledge_repo_configured:
        return None
    reader = GitHubClient(ours.knowledge_repo, ours.knowledge_github_token.get_secret_value())
    return KnowledgeRepo(reader, ours.knowledge_branch, ours.knowledge_path)


def create_app(deps: AppDeps, *, start_worker: bool = True) -> FastAPI:
    """Build the app. With ``start_worker``, a background worker drafts due leads from startup
    until shutdown, a pass every ``WORKER_INTERVAL_SECONDS``, and offerings served from an API
    are fetched again every ``OFFERINGS_REFRESH_SECONDS``."""
    session_secret = deps.settings.session_secret.get_secret_value()
    # A blank key is public knowledge: anyone could sign {"logged_in": true} and skip login.
    if not session_secret.strip():
        raise ValueError("SESSION_SECRET is empty; set it to a long random value")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        worker = refresher = sender = syncer = None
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
            refresher = RefreshThread(deps.holder, deps.settings.offerings_refresh_seconds)
            refresher.start()
            # Checks the repo's base branch for a new commit (BW-111), and syncs soon after
            # GitHub's webhook wakes it (BW-112).
            syncer = app.state.knowledge_syncer
            if syncer is not None:
                syncer.start()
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
            if worker is not None:
                worker.stop()

    # Raises when a stored secret can't be read (no WINGMAN_SECRETS_KEY, or another one).
    deps.workspace_settings.load(deps.session_factory)
    integration = deps.integration.load(deps.session_factory)
    # Each set of knowledge files that goes live is kept, so it can be seen and restored.
    deps.holder.keep_versions(VersionLog(deps.session_factory))
    # Offerings sent over the API (BW-130) are kept in the database, through the app's sessions
    # so their `knowledge.changed` is written whenever events are on (BW-129 can switch them on
    # at any time). A holder built without a store (a test's) reads the kept list here.
    deps.holder.keep_sent(SentOfferingsStore(deps.session_factory))
    if deps.holder.repo is not None:
        # In repo mode the owner's edits go to a draft branch, not live (BW-113).
        deps.holder.keep_drafts(
            make_draft_store(deps.settings, deps.resolved, deps.holder, deps.session_factory)
        )

    app = FastAPI(
        title="Wingman", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.state.deps = deps
    app.state.integration = integration
    app.state.knowledge_syncer = (
        SyncThread(deps.holder, deps.settings.knowledge_sync_seconds)
        if deps.holder.repo is not None
        else None
    )
    # The last signed delivery from GitHub's webhook, for the Knowledge page.
    app.state.github_delivery = None
    app.state.setup_runner = setup_page.SetupRunner()
    deps.changes.watch(deps.session_factory)
    app.state.stream_timing = events.StreamTiming()
    app.state.templates = Jinja2Templates(directory=WEB_DIR / "templates")
    app.state.templates.env.globals["waiting_count"] = _waiting_count
    app.state.templates.env.globals["default_live_url"] = dashboard.default_live_url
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
    # Switched off, the simulator's routes don't exist at all (404), not just hidden.
    if deps.settings.simulator_enabled:
        app.include_router(simulator.router)
    return app


def _waiting_count(request: Request) -> int:
    """Drafts waiting for the owner, for the Queue link in every page's navigation."""
    with request.app.state.deps.session_factory() as session:
        return session.scalar(
            for_workspace(select(func.count()), Draft, DEFAULT_WORKSPACE_ID)
            .select_from(Draft)
            .where(Draft.status == "pending")
        )


def _to_login(request: Request, exc: auth.LoginRequired) -> Response:
    # htmx follows a plain redirect inside the swapped fragment, which would put the login
    # page inside a card; HX-Redirect makes it load the login page as a whole page.
    if request.headers.get("HX-Request"):
        return Response(status_code=401, headers={"HX-Redirect": "/login"})
    return RedirectResponse("/login", status_code=303)
