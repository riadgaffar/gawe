"""Migration 0020 (M39 plan S5): its Alembic wrapper, down and up again, in a throwaway schema.

The SQL itself is checked by `make test-schema` (tests/sql/test_people_changes.sql): the fence,
the proposer, the voided and latest approval, and the grants on the new signature.
"""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")

from sqlalchemy import text  # noqa: E402

ROOT = Path(__file__).parents[2]
OLD = "apply_people_change(uuid)"
NEW = "apply_people_change(uuid, text, text, integer, timestamptz)"


def wrapper() -> ModuleType:
    path = ROOT / "migrations/versions/0020_governed_fence.py"
    spec = importlib.util.spec_from_file_location("migration_0020", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(engine: Any, step: str) -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        getattr(wrapper(), step)()


def state(engine: Any, signature: str) -> tuple[bool, bool, bool, bool]:
    """Exists, gawe_app may call it, PUBLIC may not, and its path is pinned to the schema."""
    with engine.connect() as conn:
        found = conn.execute(text("SELECT to_regprocedure(:s)"), {"s": signature}).scalar()
        if found is None:
            return False, False, False, False
        app, public, pinned = conn.execute(
            text(
                "SELECT has_function_privilege('gawe_app', :s, 'EXECUTE'), "
                "has_function_privilege('public', :s, 'EXECUTE'), "
                "proconfig = ARRAY[format('search_path=pg_catalog, %s, pg_temp', "
                "current_schema())] FROM pg_proc WHERE oid = to_regprocedure(:s)"
            ),
            {"s": signature},
        ).one()
        return True, bool(app), not public, bool(pinned)


def test_down_restores_0017s_function_and_up_brings_back_the_fence(pg_engine: Any) -> None:
    assert state(pg_engine, NEW) == (True, True, True, True)
    assert state(pg_engine, OLD) == (False, False, False, False)
    run(pg_engine, "downgrade")
    assert state(pg_engine, OLD) == (True, True, True, True)
    assert state(pg_engine, NEW) == (False, False, False, False)
    run(pg_engine, "upgrade")
    assert state(pg_engine, NEW) == (True, True, True, True)
    assert state(pg_engine, OLD) == (False, False, False, False)
