"""Postgres implementation of AttemptStore (M37 D10): insert and read, never change."""

from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from gawe.core.document_attempts import DocumentAttempt
from gawe.db.bind import Bind, connection_for

_UNIQUE_VIOLATION = "23505"

_INSERT = text(
    "INSERT INTO document_attempts (id, tenant_id, profile, source_id, outcome, code, run_id, "
    "acting_user_id, created_at) VALUES (CAST(:attempt_id AS uuid), CAST(:tenant_id AS uuid), "
    ":profile, :source_id, :outcome, :code, CAST(:run_id AS uuid), "
    "CAST(:acting_user_id AS uuid), :created_at)"
)
_COLUMNS = (
    "CAST(id AS text) AS attempt_id, CAST(tenant_id AS text) AS tenant_id, profile, source_id, "
    "outcome, code, CAST(run_id AS text) AS run_id, CAST(acting_user_id AS text) AS "
    "acting_user_id, created_at"
)
_FOR_TENANT = text(
    f"SELECT {_COLUMNS} FROM document_attempts WHERE tenant_id = CAST(:tenant_id AS uuid) "
    "AND (CAST(:since AS timestamptz) IS NULL OR created_at >= CAST(:since AS timestamptz)) "
    "ORDER BY created_at, id"
)


class PostgresAttemptStore:
    def __init__(self, bind: Bind) -> None:
        self._bind = bind

    def add(self, attempt: DocumentAttempt) -> None:
        params: dict[str, Any] = attempt.model_dump()
        with connection_for(self._bind) as conn:
            try:
                with conn.begin_nested():
                    conn.execute(_INSERT, params)
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) == _UNIQUE_VIOLATION:
                    raise ValueError(f"attempt {attempt.attempt_id} already exists") from exc
                raise

    def for_tenant(self, tenant_id: str, *, since: datetime | None = None) -> list[DocumentAttempt]:
        with connection_for(self._bind) as conn:
            rows = (
                conn.execute(_FOR_TENANT, {"tenant_id": tenant_id, "since": since}).mappings().all()
            )
        return [DocumentAttempt(**dict(row)) for row in rows]
