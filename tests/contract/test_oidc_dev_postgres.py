"""`make oidc-dev` gives the dev tenant a governing pair, so the People page works locally.
Skipped unless GAWE_TEST_DATABASE_URL is set (see conftest)."""

import importlib.util
import sys
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")

from sqlalchemy import text  # noqa: E402

from gawe.admin import commands  # noqa: E402
from gawe.db.people_changes_store import governing_pair  # noqa: E402

ROOT = Path(__file__).parents[2]
ISSUER = "http://localhost:8080/realms/gawe"


def oidc_dev() -> ModuleType:
    spec = importlib.util.spec_from_file_location("oidc_dev", ROOT / "scripts" / "oidc_dev.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("oidc_dev", module)
    spec.loader.exec_module(module)
    return module


def new_tenant(engine: Any) -> str:
    tenant = str(uuid.uuid4())
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO tenants (id, name) VALUES (CAST(:t AS uuid), :n)"),
            {"t": tenant, "n": f"oidc-dev-{tenant[:8]}"},
        )
    return tenant


def roles(engine: Any, tenant: str, email: str) -> list[str]:
    return commands.change_roles(engine, tenant, email, add=(), remove=())


def link(engine: Any, tenant: str, email: str) -> None:
    commands.link(engine, tenant, email, issuer=ISSUER, subject=f"{tenant}-{email}")


def test_alice_and_bob_are_the_governing_pair_and_carol_is_not_invited(pg_engine: Any) -> None:
    script = oidc_dev()
    tenant = new_tenant(pg_engine)
    script.invite_people(pg_engine, tenant)
    for email in ("alice@dev.test", "bob@dev.test", "fiona@dev.test"):
        link(pg_engine, tenant, email)
    assert roles(pg_engine, tenant, "alice@dev.test") == ["admin", "case_manager"]
    assert roles(pg_engine, tenant, "bob@dev.test") == ["legal_reviewer", "security_admin"]
    assert roles(pg_engine, tenant, "fiona@dev.test") == ["finance_approver"]
    with pg_engine.connect() as conn:
        assert governing_pair(conn, tenant)
        carol = conn.execute(
            text(
                "SELECT 1 FROM users WHERE tenant_id = CAST(:t AS uuid) "
                "AND email = 'carol@dev.test'"
            ),
            {"t": tenant},
        ).first()
    assert carol is None


def test_a_person_linked_by_an_older_run_keeps_the_link_and_gets_the_missing_roles(
    pg_engine: Any,
) -> None:
    script = oidc_dev()
    tenant = new_tenant(pg_engine)
    # What the older script did: one role each, then the first sign-in linked them.
    for email, role in (("alice@dev.test", "case_manager"), ("bob@dev.test", "legal_reviewer")):
        commands.invite(pg_engine, tenant, email, roles=[role], allow_no_governing_pair=True)
        link(pg_engine, tenant, email)
    lines = script.invite_people(pg_engine, tenant)
    assert lines == [
        "left alice@dev.test linked; roles now admin, case_manager",
        "left bob@dev.test linked; roles now legal_reviewer, security_admin",
        "invited fiona@dev.test (finance_approver)",  # new to this tenant: a plain invite
    ]
    with pg_engine.connect() as conn:
        links = conn.execute(
            text("SELECT count(*) FROM user_identities WHERE tenant_id = CAST(:t AS uuid)"),
            {"t": tenant},
        ).scalar_one()
    assert links == 2
    # Another run changes nothing more; fiona, never linked, is simply invited again.
    assert script.invite_people(pg_engine, tenant) == lines
