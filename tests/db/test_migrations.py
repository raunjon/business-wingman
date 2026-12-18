"""The hand-written migrations must build exactly the schema the models describe."""

from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from wingman_leads.db.base import Base

ROOT = Path(__file__).resolve().parents[2]


def alembic_config(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url)
    return config


def test_upgrade_and_downgrade(tmp_path):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    config = alembic_config(url)

    command.upgrade(config, "head")
    engine = create_engine(url)
    tables = set(inspect(engine).get_table_names())
    assert {"leads", "messages", "drafts", "category_settings"} <= tables

    command.downgrade(config, "base")
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    engine.dispose()


def test_migration_matches_models(tmp_path):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    command.upgrade(alembic_config(url), "head")

    engine = create_engine(url)
    with engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        diff = compare_metadata(context, Base.metadata)
    engine.dispose()

    assert diff == []


def tables_in(db_file: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_file}")
    names = set(inspect(engine).get_table_names())
    engine.dispose()
    return names


def test_url_comes_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    target = tmp_path / "from_dotenv.db"
    (tmp_path / ".env").write_text(f"DATABASE_URL=sqlite:///{target}\n")

    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")

    assert "leads" in tables_in(target)
    assert not (tmp_path / "data").exists()


def test_exported_url_beats_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    exported = tmp_path / "exported.db"
    (tmp_path / ".env").write_text(f"DATABASE_URL=sqlite:///{tmp_path / 'from_dotenv.db'}\n")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{exported}")

    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")

    assert "leads" in tables_in(exported)
    assert not (tmp_path / "from_dotenv.db").exists()
