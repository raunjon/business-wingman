"""The `wingman` command: `serve` runs Wingman, `check` checks a knowledge folder, `templates
refresh` reads the WhatsApp account's templates into templates.yaml, `copy-db` copies a database
for a PR preview, `setup` asks the setup agent to propose template purposes and a conversion
path, `workspaces` makes, lists, suspends and resumes workspaces."""

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import anthropic
import httpx
import typer
import uvicorn
from pydantic import ValidationError
from sqlalchemy.orm import Session

from wingman_leads import __version__
from wingman_leads.assistant.claude import BudgetReached, ClaudeClient
from wingman_leads.channels.whatsapp_templates import MetaTemplates, TemplatesFetchError
from wingman_leads.core import workspaces
from wingman_leads.core.claude_accounts import WorkspaceAccount, own_key
from wingman_leads.core.drafting import current_choice
from wingman_leads.core.integration import Integration
from wingman_leads.core.secrets import SecretsKeyError
from wingman_leads.core.settings_changes import Who
from wingman_leads.core.workspace_settings import InvalidSettings, WorkspaceSettings
from wingman_leads.db.base import make_engine, make_session_factory, utcnow
from wingman_leads.db.copy import CopySkipped, copy_database
from wingman_leads.db.migrate import upgrade_to_head
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID
from wingman_leads.knowledge.check import check_knowledge, path_notices
from wingman_leads.knowledge.holder import from_repo_message
from wingman_leads.knowledge.loader import NOT_FETCHED, build_knowledge, read_folder
from wingman_leads.knowledge.models import KnowledgeError
from wingman_leads.knowledge.sent_offerings import SentOfferingsStore
from wingman_leads.knowledge.templates_refresh import refresh_folder, refresh_holder
from wingman_leads.notify.base import make_notifier
from wingman_leads.settings import (
    KnowledgeSettings,
    ResolvedSettings,
    Settings,
    TemplatesFields,
    TemplatesSettings,
    get_settings,
)
from wingman_leads.setup_agent.agent import run_setup
from wingman_leads.setup_agent.service import fetch_offerings
from wingman_leads.setup_agent.store import describe, save_run
from wingman_leads.web.app import (
    build_deps,
    create_app,
    make_draft_store,
    make_holder,
    workspace_folder,
)

app = typer.Typer(help="Wingman: an AI that works your WhatsApp leads.", no_args_is_help=True)
templates_app = typer.Typer(help="The WhatsApp account's message templates.", no_args_is_help=True)
app.add_typer(templates_app, name="templates")
workspaces_app = typer.Typer(
    help="The workspaces of this Wingman, one per business (as the admin API does).",
    no_args_is_help=True,
)
app.add_typer(workspaces_app, name="workspaces")

NO_TEMPLATE_CREDENTIALS = (
    "Wingman can't read your templates: set WHATSAPP_ACCESS_TOKEN and "
    "WHATSAPP_BUSINESS_ACCOUNT_ID in .env (a system-user token with the "
    "whatsapp_business_management permission, and the WhatsApp Business Account's id). "
    "Or write templates.yaml by hand."
)


@app.callback()
def main() -> None:
    """Keep `wingman` a command group."""


@app.command()
def version() -> None:
    """Print the installed version."""
    typer.echo(__version__)


@app.command()
def check(
    folder: Annotated[
        Path | None,
        typer.Argument(help="Knowledge folder to check. Default: KNOWLEDGE_DIR."),
    ] = None,
    workspace: Annotated[
        str | None,
        typer.Option(
            help="Check this workspace's folder (by its slug), with its own settings and any "
            "offerings sent for it."
        ),
    ] = None,
) -> None:
    """Check a knowledge folder. Prints OK <version> and exits 0, or lists problems and exits 1.
    If settings.yaml sets offerings_url, the offerings are fetched from it and checked too."""
    sent = None
    if workspace is not None:
        if folder is not None:
            typer.echo("Give a folder or --workspace, not both.")
            raise typer.Exit(code=1)
        folder, ours, sent = _workspace_knowledge(workspace)
    else:
        ours = KnowledgeSettings()
        folder = folder if folder is not None else ours.knowledge_dir
    if not folder.is_dir():
        _fail(folder, [f"{folder} is not a folder"])

    files = read_folder(folder)
    # Sent offerings replace the folder's, so there is nothing to fetch.
    body, fetch_problems = (None, []) if sent is not None else fetch_offerings(files, ours)
    try:
        knowledge = build_knowledge(files, body, sent=sent)
    except KnowledgeError as exc:
        # After a failed fetch, the fetch's own line says why there are no offerings.
        _fail(folder, fetch_problems + [e for e in exc.errors if e != NOT_FETCHED])

    problems = check_knowledge(knowledge)
    if problems:
        _fail(folder, problems)
    typer.echo(f"OK {knowledge.version}")
    for notice in path_notices(knowledge):
        typer.echo(f"Note: {notice}")


def _workspace_knowledge(slug: str) -> tuple[Path, ResolvedSettings, bytes | None]:
    """The folder and settings of a workspace, and the offerings sent for it, if any."""
    settings = _settings()
    with _database() as (session, workspace_settings):
        workspace = workspaces.get(session, slug)
        if workspace is None:
            typer.echo(f"There is no workspace '{slug}'.")
            raise typer.Exit(code=1)
        ours = workspace_settings.resolve(session, workspace.id)
        default = workspace.id == DEFAULT_WORKSPACE_ID
        folder = ours.knowledge_dir if default else workspace_folder(settings, slug)
        sessions = make_session_factory(session.get_bind())
        sent = SentOfferingsStore(sessions, workspace.id).load()
    return folder, ours, sent.body if sent is not None else None


@templates_app.command("refresh")
def refresh_templates(
    folder: Annotated[
        Path | None,
        typer.Argument(
            help="Knowledge folder to write templates.yaml into. Default: KNOWLEDGE_DIR."
        ),
    ] = None,
) -> None:
    """Read every template on the WhatsApp account into templates.yaml. Each template's purpose
    and each variable's source are kept; templates gone from the account are marked missing. A
    running Wingman uses the new file after Reload."""
    try:
        settings = TemplatesSettings()
    except ValidationError as exc:
        names = sorted({str(error["loc"][0]).upper() for error in exc.errors() if error["loc"]})
        typer.echo(f"Settings are invalid: {', '.join(names)}. Fix them in .env.")
        raise typer.Exit(code=1) from None
    # A folder given is a local copy, with .env's account; else the workspace's own settings
    # (BW-120) say which folder or repo, and which account.
    ours = (_stored_over_env() if folder is None else None) or settings
    repo_mode = folder is None and ours.knowledge_repo is not None
    folder = folder if folder is not None else ours.knowledge_dir
    if not repo_mode and not folder.is_dir():
        _fail(folder, [f"{folder} is not a folder"])
    if not ours.templates_configured:
        typer.echo(NO_TEMPLATE_CREDENTIALS)
        raise typer.Exit(code=1)

    if repo_mode:
        # BW-116: the folder follows the repo, so the refresh opens its own pull request (or adds
        # to the one still open) like the dashboard's; pass a folder to write a local copy.
        _refresh_through_repo()
        return
    source = _templates_source(ours, settings.whatsapp_graph_version)
    try:
        report = refresh_folder(folder, source)
    except TemplatesFetchError as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=1) from None
    except KnowledgeError as exc:
        _fail(folder, exc.errors)
    typer.echo(f"Wrote {folder / 'templates.yaml'}.")
    for line in report.summary():
        typer.echo(line)
    typer.echo("Reload Wingman (Settings > Reload) if it is running, so it uses them.")


def _refresh_through_repo() -> None:
    settings = _settings()
    upgrade_to_head(settings.database_url)
    workspace_settings = _workspace_settings(settings)
    ours = workspace_settings.current()
    source = _templates_source(ours, settings.whatsapp_graph_version)
    if not ours.knowledge_dir.exists():
        ours.knowledge_dir.mkdir(parents=True)  # filled from the repo
    try:
        holder = make_holder(settings, ours)
    except KnowledgeError as exc:
        _fail(ours.knowledge_dir, exc.errors)
    # Events set over the API (BW-129) count too: read when this command starts.
    integration = Integration(workspace_settings)
    sessions = make_session_factory(
        make_engine(settings.database_url), events=integration.events_enabled
    )
    integration.load(sessions)
    holder.keep_drafts(make_draft_store(settings, ours, holder, sessions))
    outcome = refresh_holder(holder, source)
    if not outcome.ok:
        typer.echo("Templates were not refreshed: " + " ".join(outcome.errors))
        raise typer.Exit(code=1)
    pull = outcome.pull
    if pull is not None and pull.number is not None:
        typer.echo(f"Opened PR #{pull.number} on {ours.knowledge_repo}: {pull.url}")
    elif pull is not None:
        typer.echo("A pull request is being opened; Wingman looks it up on its next check.")
    for line in outcome.report.summary():
        typer.echo(line)
    typer.echo("It goes live when the pull request is merged on GitHub.")


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Address to listen on.")] = "0.0.0.0",
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8000,
) -> None:
    """Run Wingman: migrate the database, check the knowledge (with any offerings sent over the
    API, kept in the database), then serve the dashboard and run the background worker. Refuses
    to start if the knowledge folder has problems."""
    _configure_logging()
    settings = _settings()
    # First: the workspace's own settings (BW-120) and offerings sent over the API (BW-130) are
    # read from the database at start.
    upgrade_to_head(settings.database_url)
    workspace_settings = _workspace_settings(settings)
    ours = workspace_settings.current()
    folder = ours.knowledge_dir
    if ours.knowledge_repo_configured and not folder.exists():
        folder.mkdir(parents=True)  # filled from the repo on start
    if not folder.is_dir():
        _fail(folder, [f"{folder} is not a folder"])
    try:
        holder = make_holder(settings, ours)
    except KnowledgeError as exc:
        _fail(folder, exc.errors)

    status = holder.repo_status
    if status is not None and status.live_commit is not None:
        typer.echo(f"Knowledge synced from {status.repo} at {status.live_commit[:7]}")
    elif status is not None:
        typer.echo(
            f"Knowledge NOT synced from {status.repo}; starting on {folder}: "
            + "; ".join(status.problems)
        )
    typer.echo(f"Knowledge {holder.current.version}; database migrated. Serving on {host}:{port}")
    # Open event streams (BW-55) would otherwise hold a restart up until they end by themselves.
    uvicorn.run(
        create_app(build_deps(settings, holder, workspace_settings)),
        host=host,
        port=port,
        timeout_graceful_shutdown=3,
    )


@app.command()
def setup(
    folder: Annotated[
        Path | None,
        typer.Argument(help="Knowledge folder to look at. Default: KNOWLEDGE_DIR."),
    ] = None,
) -> None:
    """Ask the setup agent to propose each template's purpose and variable sources and a
    conversion path (path.yaml), and to list the missing templates. Templates are read from
    WhatsApp first when the credentials are set. The proposal is saved and printed as diffs;
    no knowledge file is changed."""
    settings = _settings()
    upgrade_to_head(settings.database_url)
    workspace_settings = _workspace_settings(settings)
    ours = workspace_settings.current()
    repo_owned = folder is None and ours.knowledge_repo is not None
    folder = folder if folder is not None else ours.knowledge_dir
    if not folder.is_dir():
        _fail(folder, [f"{folder} is not a folder"])
    if repo_owned and ours.templates_configured:
        typer.echo(
            f"Templates were not refreshed ({from_repo_message(ours.knowledge_repo)}); "
            "using templates.yaml as it is."
        )
    elif ours.templates_configured:
        try:
            for line in _refresh_templates(ours, settings.whatsapp_graph_version, folder):
                typer.echo(line)
        except (TemplatesFetchError, KnowledgeError) as exc:
            why = "; ".join(exc.errors) if isinstance(exc, KnowledgeError) else str(exc)
            typer.echo(f"Templates were not refreshed ({why}); using templates.yaml as it is.")

    files = read_folder(folder)
    body, fetch_problems = fetch_offerings(files, ours)
    try:
        build_knowledge(files, body)
    except KnowledgeError as exc:
        _fail(folder, fetch_problems + [e for e in exc.errors if e != NOT_FETCHED])

    session_factory = make_session_factory(make_engine(settings.database_url))
    with session_factory() as session:
        choice = current_choice(session, ours)
        client = _paying_client(settings, workspace_settings)
        try:
            client.check()
        except BudgetReached as exc:
            typer.echo(f"{exc} (HOST_KEY_MONTHLY_CAP_USD), so Claude wasn't asked.")
            raise typer.Exit(code=1) from None
        typer.echo(f"Asking {choice.model} ({choice.effort} effort); this takes a minute or two.")
        run = run_setup(client, choice, files, body)
        row = save_run(session, run, now=datetime.now(UTC))
        for line in describe(row):
            typer.echo(line)
    if run.error:
        raise typer.Exit(code=1)
    typer.echo("")
    typer.echo("Nothing was written to the knowledge folder. Review the proposal above.")


@app.command("copy-db")
def copy_db(
    source: Annotated[Path, typer.Argument(help="The SQLite database to copy (read only).")],
    target: Annotated[Path, typer.Argument(help="Where the copy goes; must not hold data yet.")],
) -> None:
    """Copy a Wingman database, e.g. staging's into a new PR preview. Exits 3, having copied
    nothing, when there's no source, the target already has data, or this build doesn't know the
    source's schema."""
    try:
        revision = copy_database(source, target)
    except CopySkipped as exc:
        typer.echo(f"Not copied: {exc}")
        raise typer.Exit(code=3) from None
    typer.echo(f"Copied {source} to {target} (schema {revision})")


@workspaces_app.command("create")
def create_workspace(
    slug: Annotated[
        str, typer.Argument(help="Its short name: lower-case letters, digits and single hyphens.")
    ],
    name: Annotated[str, typer.Argument(help="The business's name, for people.")],
    settings_file: Annotated[
        typer.FileText | None,
        typer.Option(
            "--settings",
            help='A JSON file of its settings, such as {"wingman_effort": "low"}; - reads '
            "standard input, so a secret needn't be in a file or the command.",
        ),
    ] = None,
) -> None:
    """Make a workspace and its first API key, printed this once. A running Wingman accepts the
    key at once."""
    try:
        changes = json.load(settings_file) if settings_file is not None else {}
    except ValueError:
        changes = None
    if not isinstance(changes, dict):
        typer.echo("The settings must be a JSON object of names and values.")
        raise typer.Exit(code=1)
    with _database() as (session, workspace_settings):
        try:
            _, key, secret = workspaces.create(
                session, workspace_settings, slug, name, changes, who=_HOST, now=datetime.now(UTC)
            )
        except InvalidSettings as exc:
            typer.echo("The settings don't pass, so nothing was written:")
            for error in exc.errors:
                typer.echo(f"- {error}")
            raise typer.Exit(code=1) from None
        except ValueError as exc:
            typer.echo(str(exc))
            raise typer.Exit(code=1) from None
    typer.echo(f"Created workspace '{slug}'. Its API key '{key.name}', shown only now:")
    typer.echo(secret)


@workspaces_app.command("list")
def list_workspaces() -> None:
    """Each workspace's slug, status, name and last activity."""
    with _database() as (session, _):
        for workspace in workspaces.every(session):
            at = workspaces.last_activity(session, workspace.id)
            last = f"last active {at:%Y-%m-%d %H:%M} UTC" if at is not None else "never active"
            typer.echo(f"{workspace.slug}  {workspace.status}  {workspace.name}  ({last})")


@workspaces_app.command("suspend")
def suspend_workspace(slug: Annotated[str, typer.Argument(help="Its slug.")]) -> None:
    """Refuse the workspace's API keys, at once. All its data is kept."""
    _set_status(slug, "suspended")
    typer.echo(f"Workspace '{slug}' is suspended.")


@workspaces_app.command("resume")
def resume_workspace(slug: Annotated[str, typer.Argument(help="Its slug.")]) -> None:
    """Let a suspended workspace's API keys work again."""
    _set_status(slug, "active")
    typer.echo(f"Workspace '{slug}' is active.")


# Who the settings history says made a change here.
_HOST = Who(by="cli")


def _set_status(slug: str, status: str) -> None:
    with _database() as (session, _):
        workspace = workspaces.get(session, slug)
        if workspace is None:
            typer.echo(f"There is no workspace '{slug}'.")
            raise typer.Exit(code=1)
        workspaces.set_status(session, workspace, status, who=_HOST, now=datetime.now(UTC))


@contextmanager
def _database() -> Iterator[tuple[Session, WorkspaceSettings]]:
    """A session on the migrated database, and the workspaces' settings in it."""
    settings = _settings()
    upgrade_to_head(settings.database_url)
    workspace_settings = _workspace_settings(settings)
    engine = make_engine(settings.database_url)
    try:
        with make_session_factory(engine)() as session:
            yield session, workspace_settings
    finally:
        engine.dispose()


def _settings() -> Settings:
    """Every setting, or a message naming what is missing and exit 1."""
    try:
        return get_settings()
    except ValidationError as exc:
        errors = exc.errors()
        names = sorted({str(error["loc"][0]).upper() for error in errors if error["loc"]})
        if names:
            typer.echo(f"Settings are missing or invalid: {', '.join(names)}. Set them in .env.")
        # A rule across several settings (half a WhatsApp configuration) has no single name;
        # its message says what to set.
        for error in errors:
            if not error["loc"]:
                typer.echo(error["msg"].removeprefix("Value error, "))
        raise typer.Exit(code=1) from None


def _workspace_settings(settings: Settings) -> WorkspaceSettings:
    """The workspaces' stored settings, from a migrated database, or a message saying why they
    can't be used (a stored secret with no WINGMAN_SECRETS_KEY, say) and exit 1."""
    engine = make_engine(settings.database_url)
    try:
        return WorkspaceSettings(settings).load(make_session_factory(engine))
    except SecretsKeyError as exc:
        typer.echo(str(exc))
    except InvalidSettings as exc:
        typer.echo("The settings stored in the database don't fit those in .env:")
        for error in exc.errors:
            typer.echo(f"- {error}")
    finally:
        engine.dispose()
    raise typer.Exit(code=1)


def _stored_over_env() -> ResolvedSettings | None:
    """The default workspace's settings, stored ones included. None when the app's own required
    settings aren't set: `templates refresh` also runs with only the account's, from .env."""
    try:
        settings = get_settings()
    except ValidationError as exc:
        if any(error["type"] == "missing" for error in exc.errors()):
            return None
        settings = _settings()  # says what is wrong and exits
    upgrade_to_head(settings.database_url)
    return _workspace_settings(settings).current()


def _templates_source(account: TemplatesFields, graph_version: str) -> MetaTemplates:
    return MetaTemplates(
        account.whatsapp_access_token.get_secret_value(),
        account.whatsapp_business_account_id,
        version=graph_version,
        client=httpx.Client(),
    )


def _refresh_templates(ours: ResolvedSettings, graph_version: str, folder: Path) -> list[str]:
    """Read the account's templates into templates.yaml; the refresh's summary lines."""
    source = _templates_source(ours, graph_version)
    report = refresh_folder(folder, source)
    return [
        f"Read the templates from WhatsApp into {folder / 'templates.yaml'}.",
        *report.summary(),
    ]


def _claude_client(ours: ResolvedSettings) -> anthropic.Anthropic:
    key = ours.anthropic_api_key
    return anthropic.Anthropic(api_key=key.get_secret_value()) if key else anthropic.Anthropic()


def _paying_client(settings: Settings, workspace_settings: WorkspaceSettings) -> ClaudeClient:
    """The default workspace's client with its cap and key status, as the running app's (BW-125)."""
    ours = workspace_settings.current()
    integration = Integration(workspace_settings)
    # Its own sessions, with events on: reaching the cap is told about once, wherever it happens.
    sessions = make_session_factory(
        make_engine(settings.database_url), events=integration.events_enabled
    )
    integration.load(sessions)
    with sessions() as session:
        key, _ = own_key(workspace_settings, session, DEFAULT_WORKSPACE_ID)
    account = WorkspaceAccount(
        workspace_id=DEFAULT_WORKSPACE_ID,
        sessions=sessions,
        settings=workspace_settings,
        notifier=lambda: make_notifier(settings.ntfy_url, ours.ntfy_topic, httpx.Client()),
        clock=utcnow,
        base_url=settings.public_base_url,
        key=key,
    )
    return ClaudeClient(_claude_client(ours), "own" if key else "host", account)


def _configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s [%(name)s] %(message)s")
    logging.getLogger("wingman_leads").setLevel(logging.INFO)
    # httpx logs every request URL at INFO; the ntfy URL carries the topic, which is a secret.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _fail(folder: Path, problems: list[str]) -> None:
    noun = "problem" if len(problems) == 1 else "problems"
    typer.echo(f"{len(problems)} {noun} in {folder}:")
    for problem in problems:
        typer.echo(f"- {problem}")
    raise typer.Exit(code=1)
