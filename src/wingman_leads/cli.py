"""The `wingman` command. `serve` and `check` are added by later tickets."""

import typer

from wingman_leads import __version__

app = typer.Typer(help="Wingman: an AI that works your WhatsApp leads.", no_args_is_help=True)


@app.callback()
def main() -> None:
    """Keep `wingman` a command group even while it has a single subcommand."""


@app.command()
def version() -> None:
    """Print the installed version."""
    typer.echo(__version__)
