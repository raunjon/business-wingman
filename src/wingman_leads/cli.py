"""The `wingman` command: `serve` runs Wingman, `check` checks a knowledge folder."""

import logging
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from pydantic import ValidationError

from wingman_leads import __version__
from wingman_leads.db.migrate import upgrade_to_head
from wingman_leads.knowledge.check import check_knowledge
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import KnowledgeError
from wingman_leads.settings import get_knowledge_dir, get_settings
from wingman_leads.web.app import build_deps, create_app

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
    """Check a knowledge folder. Prints OK <version> and exits 0, or lists problems and exits 1."""
    folder = folder if folder is not None else get_knowledge_dir()
    if not folder.is_dir():
        _fail(folder, [f"{folder} is not a folder"])

    try:
        knowledge = load_knowledge(folder)
    except KnowledgeError as exc:
        _fail(folder, exc.errors)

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
        names = sorted({str(error["loc"][0]).upper() for error in exc.errors() if error["loc"]})
        typer.echo(f"Settings are missing or invalid: {', '.join(names)}. Set them in .env.")
        raise typer.Exit(code=1) from None

    folder = settings.knowledge_dir
    if not folder.is_dir():
        _fail(folder, [f"{folder} is not a folder"])
    try:
        holder = KnowledgeHolder(folder)
    except KnowledgeError as exc:
        _fail(folder, exc.errors)

    upgrade_to_head(settings.database_url)
    typer.echo(f"Knowledge {holder.current.version}; database migrated. Serving on {host}:{port}")
    uvicorn.run(create_app(build_deps(settings, holder)), host=host, port=port)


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
