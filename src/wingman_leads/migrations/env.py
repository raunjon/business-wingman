"""Alembic environment. The database URL comes from the `sqlalchemy.url` option when a caller
sets one (tests do), otherwise from the app's own settings: an exported DATABASE_URL, then
DATABASE_URL in `.env`, then the SQLite default. So migrations hit the database the app uses."""

from logging.config import fileConfig

from alembic import context

from wingman_leads.db import models  # noqa: F401  (registers the tables on Base.metadata)
from wingman_leads.db.base import Base, make_engine
from wingman_leads.settings import DatabaseSettings

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def database_url() -> str:
    return config.get_main_option("sqlalchemy.url") or DatabaseSettings().database_url


def run_migrations_offline() -> None:
    url = database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=url.startswith("sqlite"),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = make_engine(database_url())
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=connection.dialect.name == "sqlite",
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
