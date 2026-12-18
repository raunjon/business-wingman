"""The `wingman` command. `serve` is added by a later ticket."""

from pathlib import Path
from typing import Annotated

import typer

from wingman_leads import __version__
from wingman_leads.knowledge.check import check_knowledge
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import KnowledgeError
from wingman_leads.settings import get_knowledge_dir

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


def _fail(folder: Path, problems: list[str]) -> None:
    noun = "problem" if len(problems) == 1 else "problems"
    typer.echo(f"{len(problems)} {noun} in {folder}:")
    for problem in problems:
        typer.echo(f"- {problem}")
    raise typer.Exit(code=1)
