"""The dashboard web app: login, a phone-friendly layout and a health check.

Pages are server-rendered with Jinja; htmx (vendored in ``static/``) adds partial
updates where a page needs them. Every route except ``/healthz``, ``/login`` and
``/static`` needs a logged-in session.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from wingman_leads.assistant.drafter import Drafter
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.db.base import utcnow
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.notify.base import Notifier
from wingman_leads.settings import Settings
from wingman_leads.web import auth, dashboard, settings_page, simulator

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
    # Used by the simulator's "run due now" (BW-22) and the background worker (BW-23).
    drafter: Drafter
    notifier: Notifier
    # "Now" for the reply window and waiting times; tests move it.
    clock: Callable[[], datetime] = field(default=utcnow)


def create_app(deps: AppDeps, *, start_worker: bool = True) -> FastAPI:
    """Build the app. ``start_worker`` is accepted now and wired to the worker in BW-23."""
    session_secret = deps.settings.session_secret.get_secret_value()
    # A blank key is public knowledge: anyone could sign {"logged_in": true} and skip login.
    if not session_secret.strip():
        raise ValueError("SESSION_SECRET is empty; set it to a long random value")

    app = FastAPI(title="Wingman", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.deps = deps
    app.state.templates = Jinja2Templates(directory=WEB_DIR / "templates")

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
    app.include_router(settings_page.router)
    # Switched off, the simulator's routes don't exist at all (404), not just hidden.
    if deps.settings.simulator_enabled:
        app.include_router(simulator.router)
    return app


def _to_login(request: Request, exc: auth.LoginRequired) -> Response:
    # htmx follows a plain redirect inside the swapped fragment, which would put the login
    # page inside a card; HX-Redirect makes it load the login page as a whole page.
    if request.headers.get("HX-Request"):
        return Response(status_code=401, headers={"HX-Redirect": "/login"})
    return RedirectResponse("/login", status_code=303)
