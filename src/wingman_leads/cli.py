"""The `wingman` command: `serve` runs Wingman, `check` checks a knowledge folder, `copy-db`
copies a database for a PR preview."""

import logging
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from pydantic import ValidationError

from wingman_leads import __version__
from wingman_leads.db.copy import CopySkipped, copy_database
from wingman_leads.db.migrate import upgrade_to_head
from wingman_leads.knowledge.check import check_knowledge
from wingman_leads.knowledge.loader import NOT_FETCHED, build_knowledge, offerings_url, read_folder
from wingman_leads.knowledge.models import KnowledgeError
from wingman_leads.knowledge.offerings_api import OfferingsApi, OfferingsFetchError, api_token
from wingman_leads.settings import KnowledgeSettings, get_settings
from wingman_leads.web.app import build_deps, create_app, make_holder

app = typer.Typer(help="Wingman: an AI that works your WhatsApp leads.", no_args_is_help=True)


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
) -> None:
    """Check a knowledge folder. Prints OK <version> and exits 0, or lists problems and exits 1.
    If settings.yaml sets offerings_url, the offerings are fetched from it and checked too."""
    knowledge_settings = KnowledgeSettings()
    folder = folder if folder is not None else knowledge_settings.knowledge_dir
    if not folder.is_dir():
        _fail(folder, [f"{folder} is not a folder"])

    files = read_folder(folder)
    url = offerings_url(files)
    body = None
    fetch_problems: list[str] = []
    if url is not None:
        try:
            body = OfferingsApi(token=api_token(knowledge_settings.offerings_api_token)).fetch(url)
        except OfferingsFetchError as exc:
            fetch_problems = [str(exc)]
    try:
        knowledge = build_knowledge(files, body)
    except KnowledgeError as exc:
        # After a failed fetch, the fetch's own line says why there are no offerings.
        _fail(folder, fetch_problems + [e for e in exc.errors if e != NOT_FETCHED])

    problems = check_knowledge(knowledge)
    if problems:
        _fail(folder, problems)
    typer.echo(f"OK {knowledge.version}")


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Address to listen on.")] = "0.0.0.0",
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8000,
) -> None:
    """Run Wingman: check the knowledge, migrate the database, then serve the dashboard and run
    the background worker. Refuses to start if the knowledge folder has problems."""
    _configure_logging()
    try:
        settings = get_settings()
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

    folder = settings.knowledge_dir
    if not folder.is_dir():
        _fail(folder, [f"{folder} is not a folder"])
    try:
        holder = make_holder(settings)
    except KnowledgeError as exc:
        _fail(folder, exc.errors)

    upgrade_to_head(settings.database_url)
    typer.echo(f"Knowledge {holder.current.version}; database migrated. Serving on {host}:{port}")
    # Open event streams (BW-55) would otherwise hold a restart up until they end by themselves.
    uvicorn.run(
        create_app(build_deps(settings, holder)),
        host=host,
        port=port,
        timeout_graceful_shutdown=3,
    )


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
