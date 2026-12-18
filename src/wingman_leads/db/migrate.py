"""Bring a database up to the latest schema, from code (used by `wingman serve`).

Uses the migrations shipped inside the package, so it works wherever the package is installed,
without the repo's `alembic.ini`.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def upgrade_to_head(database_url: str) -> None:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    # Alembic's config is a ConfigParser: `%` must be doubled, or a percent-encoded password
    # (p%40ss) breaks interpolation.
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    # Keep the app's own logging setup; alembic.ini's would replace it.
    config.attributes["configure_logger"] = False
    command.upgrade(config, "head")
