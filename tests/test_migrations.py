"""The alembic chain builds, on Postgres, the schema the models describe.

Production runs `alembic upgrade head` on Postgres at every Render build, while the other
tests use SQLite and `create_all`, so a migration is only checked here. Set
MIGRATION_DATABASE_URL to an empty Postgres database (CI does); skipped otherwise.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect

import app.main  # noqa: F401  (registers every model on Base.metadata)
from app.database import Base

URL = os.environ.get("MIGRATION_DATABASE_URL")
ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(not URL, reason="MIGRATION_DATABASE_URL (an empty Postgres database) not set")


def _alembic(*args: str) -> None:
    env = {**os.environ, "DATABASE_URL": str(URL)}
    subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, check=True)


def test_upgrade_head_matches_models():
    assert URL is not None
    _alembic("upgrade", "head")
    engine = create_engine(URL.replace("+asyncpg", ""))  # psycopg2, synchronous
    try:
        insp = inspect(engine)
        for table in Base.metadata.sorted_tables:
            assert insp.has_table(table.name), f"no migration creates table {table.name}"
            have = {c["name"] for c in insp.get_columns(table.name)}
            missing = {c.name for c in table.columns} - have
            assert not missing, f"{table.name}: no migration adds {sorted(missing)}"
    finally:
        engine.dispose()
