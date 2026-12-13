"""A Postgres schema per scenario (plan, "Settled in planning").

The shared `pg_engine` fixture makes one schema per test module, and `recover_interrupted()`
scans every unfinished run across tenants, so a run one scenario leaves waiting would be
recovered by a later scenario's restart. Each scenario here gets a fresh schema with every
migration applied, kept across its own restarts and dropped at its end. It follows `pg_engine`'s
pattern; `tests/contract/conftest.py` is unchanged.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from tests.contract.conftest import MIGRATIONS, URL


@contextmanager
def scenario_engine() -> Iterator[Any]:
    if not URL:
        pytest.skip("set GAWE_TEST_DATABASE_URL to run Postgres store tests")
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("psycopg")
    from sqlalchemy import text

    from gawe.db.session import make_engine
    from gawe.db.sqlscript import load_script, run_script

    schema = f"gawe_temporal_{uuid.uuid4().hex[:12]}"
    admin = make_engine(URL)
    with admin.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    engine = make_engine(URL, connect_args={"options": f"-c search_path={schema}"})
    try:
        with engine.begin() as conn:
            for path in MIGRATIONS:
                run_script(conn, load_script(path))
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


@pytest.fixture
def scenario_db() -> Iterator[Any]:
    with scenario_engine() as engine:
        yield engine
