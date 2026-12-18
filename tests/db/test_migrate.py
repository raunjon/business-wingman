from sqlalchemy import create_engine, inspect

from wingman_leads.db.migrate import upgrade_to_head


def test_upgrade_accepts_percent_encoded_url(tmp_path):
    # e.g. a password with an @ in it: postgresql+psycopg://user:p%40ss@host/db
    url = f"sqlite:///{tmp_path}/p%40ss.db"

    upgrade_to_head(url)

    engine = create_engine(url)
    assert "leads" in inspect(engine).get_table_names()
    engine.dispose()
