from sqlalchemy import text

from wingman_leads.db.base import make_engine


def test_sqlite_file_parent_folder_is_created(tmp_path):
    db_file = tmp_path / "data" / "nested" / "wingman.db"

    engine = make_engine(f"sqlite:///{db_file}")
    with engine.connect() as conn:
        conn.execute(text("select 1"))
    engine.dispose()

    assert db_file.exists()


def test_relative_sqlite_path_resolves_from_working_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    engine = make_engine("sqlite:///./data/wingman.db")
    with engine.connect() as conn:
        conn.execute(text("select 1"))
    engine.dispose()

    assert (tmp_path / "data" / "wingman.db").exists()


def test_in_memory_sqlite_creates_no_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    make_engine("sqlite://").dispose()
    make_engine("sqlite:///:memory:").dispose()

    assert list(tmp_path.iterdir()) == []
