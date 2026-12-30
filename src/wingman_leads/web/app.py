"""The dashboard web app: login, a phone-friendly layout and a health check.

Pages are server-rendered with Jinja; htmx (vendored in ``static/``) adds partial
updates where a page needs them. Every route except ``/healthz``, ``/login``,
``/static``, Meta's ``/webhooks/whatsapp``, GitHub's ``/webhooks/github`` and the API
(``/api/``, which needs an API key instead) needs a logged-in session.
"""

import hashlib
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
from wingman_leads.db.base import make_engine, make_session_factory, utcnow
from wingman_leads.db.models import Draft
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.knowledge.drafts import DraftStore
from wingman_leads.knowledge.github import Author, GitHubClient
from wingman_leads.knowledge.holder import (
    KnowledgeHolder,
    KnowledgeRepo,
    RefreshThread,
    SyncThread,
)
from wingman_leads.knowledge.offerings_api import OfferingsApi, api_token
from wingman_leads.knowledge.sent_offerings import SentOfferingsStore
from wingman_leads.knowledge.templates_refresh import TemplateSource
from wingman_leads.knowledge.versions import VersionLog
from wingman_leads.notify.base import Notifier, NullNotifier
from wingman_leads.notify.ntfy import NtfyNotifier
from wingman_leads.settings import Settings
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

WEB_DIR = Path(__file__).parent
SESSION_COOKIE = "wingman_session"


@dataclass(frozen=True)
class AppDeps:
    """What the web app needs."""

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
    # and the events hook. None: `create_app` makes one from the settings, which only the API
    # and the event sender then see.
    integration: Integration | None = None


def build_deps(settings: Settings, holder: KnowledgeHolder | None = None) -> AppDeps:
    """Everything a running Wingman needs, from its settings. Loading the knowledge raises
    ``KnowledgeError`` if the folder has problems; pass an already loaded ``holder`` to skip."""
    # Loaded from the database by `create_app`, once the tables exist.
    integration = Integration(settings)
    session_factory = make_session_factory(
        make_engine(settings.database_url), events=integration.events_enabled
    )
    holder = holder if holder is not None else make_holder(settings, session_factory)
    client = None
    if settings.drafter == "fake":
        drafter: Drafter = FakeDrafter([])
        opener = FakeOpener()
    else:
        key = settings.anthropic_api_key
        client = (
            anthropic.Anthropic(api_key=key.get_secret_value()) if key else anthropic.Anthropic()
        )
        drafter = ClaudeDrafter(client, lambda: _stored_choice(session_factory, settings))
        opener: OpeningWriter = ClaudeOpener(
            client, lambda: _stored_choice(session_factory, settings)
        )
    if settings.ntfy_url and settings.ntfy_topic:
        notifier: Notifier = NtfyNotifier(settings.ntfy_url, settings.ntfy_topic, httpx.Client())
    else:
        notifier = NullNotifier()
    core = MessagingCore(
        make_channels(settings, integration), lambda: holder.current.settings.debounce_seconds
    )
    return AppDeps(
        settings=settings,
        holder=holder,
        core=core,
        session_factory=session_factory,
        drafter=drafter,
        notifier=notifier,
        templates_source=make_templates_source(settings),
        claude=client,
        opener=opener,
        integration=integration,
    )


def make_templates_source(settings: Settings) -> TemplateSource | None:
    """The account's templates through the Graph API, when the token and business account id are
    set (with or without a connected number)."""
    if not settings.templates_configured:
        return None
    return MetaTemplates(
        settings.whatsapp_access_token.get_secret_value(),
        settings.whatsapp_business_account_id,
        version=settings.whatsapp_graph_version,
        client=httpx.Client(),
    )


def make_channels(settings: Settings, integration: Integration) -> dict[str, Channel]:
    """The simulator and the relay (leads passed in through the messaging API) always; the
    WhatsApp Cloud API when its token and phone number id are set. The relay's address and
    secret are read from `integration` on each send (BW-129)."""
    relay = RelayChannel(client=httpx.Client(), target=integration.relay)
    channels: dict[str, Channel] = {"simulator": SimulatorChannel(), "relay": relay}
    if settings.whatsapp_configured:
        channels["whatsapp_cloud"] = WhatsAppCloudChannel(
            settings.whatsapp_access_token.get_secret_value(),
            settings.whatsapp_phone_number_id,
            version=settings.whatsapp_graph_version,
            client=httpx.Client(),
        )
    return channels


def make_holder(
    settings: Settings, session_factory: sessionmaker[Session] | None = None
) -> KnowledgeHolder:
    """Load the knowledge, with the offerings the business's own system sent (kept in the
    database, which must be migrated), else fetching them if settings.yaml sets offerings_url.
    Raises ``KnowledgeError`` if the folder (or the API with no saved copy) has problems."""
    api = OfferingsApi(
        token=api_token(settings.offerings_api_token), saved_copy=settings.offerings_saved_copy
    )
    if session_factory is None:
        # Only read here; `create_app` writes through the app's own sessions (events on or off).
        session_factory = make_session_factory(make_engine(settings.database_url))
    return KnowledgeHolder(
        settings.knowledge_dir,
        api,
        knowledge_repo(settings),
        sent=SentOfferingsStore(session_factory),
    )


def make_draft_store(
    settings: Settings, holder: KnowledgeHolder, session_factory: sessionmaker[Session]
) -> DraftStore:
    """The owner's draft and Wingman's own pull requests, in repo mode (BW-113, BW-115, BW-116);
    the app and the CLI build it the same way."""
    return DraftStore(
        holder,
        session_factory,
        holder.repo.reader,
        branch=settings.knowledge_draft_branch,
        folder=holder.repo.path,
        author=Author(settings.knowledge_commit_name, settings.knowledge_commit_email),
        base_branch=holder.repo.branch,
        labels=[x.strip() for x in settings.knowledge_pr_labels.split(",")],
        link=settings.public_base_url,
    )


def knowledge_repo(settings: Settings) -> KnowledgeRepo | None:
    """Where the knowledge comes from in repo mode (BW-111); None without KNOWLEDGE_REPO."""
    if not settings.knowledge_repo_configured:
        return None
    reader = GitHubClient(
        settings.knowledge_repo, settings.knowledge_github_token.get_secret_value()
    )
    return KnowledgeRepo(reader, settings.knowledge_branch, settings.knowledge_path)


def _stored_choice(session_factory: sessionmaker[Session], settings: Settings) -> DraftingChoice:
    """Read for every draft, so a choice saved on the Settings page applies to the next one."""
    with session_factory() as session:
        return current_choice(session, settings)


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

    integration = (deps.integration or Integration(deps.settings)).load(deps.session_factory)
    # Each set of knowledge files that goes live is kept, so it can be seen and restored.
    deps.holder.keep_versions(VersionLog(deps.session_factory))
    # Offerings sent over the API (BW-130) are kept in the database, through the app's sessions
    # so their `knowledge.changed` is written whenever events are on (BW-129 can switch them on
    # at any time). A holder built without a store (a test's) reads the kept list here.
    deps.holder.keep_sent(SentOfferingsStore(deps.session_factory))
    if deps.holder.repo is not None:
        # In repo mode the owner's edits go to a draft branch, not live (BW-113).
        deps.holder.keep_drafts(make_draft_store(deps.settings, deps.holder, deps.session_factory))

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
    # GitHub's webhook for the knowledge repo (BW-112): public, signed, and only there when a
    # repo and its webhook secret are set.
    if deps.settings.knowledge_webhook_configured and deps.holder.repo is not None:
        app.include_router(github_webhook.router)
    # Meta's webhook: public (Meta has no session), and only there when WhatsApp is set up.
    if deps.settings.whatsapp_configured:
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
