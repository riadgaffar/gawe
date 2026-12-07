"""The same AttemptStore tests against the in-memory and Postgres implementations (M37 D10)."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from gawe.core.document_attempts import AttemptStore, DocumentAttempt, InMemoryAttemptStore
from tests.contract.conftest import ALICE, TENANT, create_run

T0 = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
OTHER_TENANT = "00000000-0000-0000-0000-0000000000a2"
OTHER_USER = "00000000-0000-0000-0000-000000000009"


class Backend:
    def __init__(self, store: AttemptStore, run_id: str) -> None:
        self.store = store
        self.run_id = run_id


@pytest.fixture(params=["memory", "postgres"])
def backend(request: pytest.FixtureRequest) -> Iterator[Backend]:
    if request.param == "memory":
        yield Backend(InMemoryAttemptStore(), str(uuid.uuid4()))
        return
    engine = request.getfixturevalue("pg_engine")  # skips when Postgres is not configured
    from sqlalchemy import text

    from gawe.db.attempt_store import PostgresAttemptStore

    conn = engine.connect()
    try:
        conn.execute(
            text("INSERT INTO tenants (id, name) VALUES (CAST(:t AS uuid), 'other')"),
            {"t": OTHER_TENANT},
        )
        conn.execute(
            text(
                "INSERT INTO users (id, tenant_id, email) "
                "VALUES (CAST(:u AS uuid), CAST(:t AS uuid), 'o@t.test')"
            ),
            {"u": OTHER_USER, "t": OTHER_TENANT},
        )
        yield Backend(PostgresAttemptStore(conn), create_run(conn))
    finally:
        conn.rollback()
        conn.close()


def attempt(**kw: Any) -> DocumentAttempt:
    base: dict[str, Any] = {
        "attempt_id": str(uuid.uuid4()),
        "tenant_id": TENANT,
        "profile": "contract_review",
        "source_id": "C-1004",
        "outcome": "refused",
        "code": "document_ambiguous",
        "acting_user_id": ALICE,
        "created_at": T0,
    }
    return DocumentAttempt(**{**base, **kw})


def test_accepted_and_refused_attempts_round_trip(backend: Backend) -> None:
    refused = attempt()
    accepted = attempt(
        outcome="accepted", code=None, run_id=backend.run_id, created_at=T0 + timedelta(seconds=1)
    )
    backend.store.add(accepted)
    backend.store.add(refused)
    assert backend.store.for_tenant(TENANT) == [refused, accepted]


def test_an_attempt_is_written_once(backend: Backend) -> None:
    first = attempt()
    backend.store.add(first)
    with pytest.raises(ValueError, match="already exists"):
        backend.store.add(attempt(attempt_id=first.attempt_id, code="document_not_found"))
    assert backend.store.for_tenant(TENANT) == [first]


def test_since_and_the_tenant_filter(backend: Backend) -> None:
    early, late = attempt(), attempt(created_at=T0 + timedelta(hours=1))
    other = attempt(tenant_id=OTHER_TENANT, acting_user_id=OTHER_USER)
    for a in (late, early, other):
        backend.store.add(a)
    assert backend.store.for_tenant(TENANT) == [early, late]
    assert backend.store.for_tenant(TENANT, since=T0 + timedelta(minutes=1)) == [late]
    assert backend.store.for_tenant(OTHER_TENANT) == [other]
