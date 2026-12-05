"""People for display, read from `users` (M36 design D5, D7)."""

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID

from gawe.api.people import Person, shown

_LOOKUP = text(
    "SELECT CAST(id AS text) AS user_id, kind, display_name, email FROM users "
    "WHERE tenant_id = CAST(:tenant AS uuid) AND id = ANY(:ids)"
).bindparams(bindparam("ids", type_=ARRAY(UUID(as_uuid=False))))


def _uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None


class PostgresPeople:
    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def lookup(self, tenant_id: str, user_ids: Sequence[str]) -> list[Person]:
        tenant = _uuid(tenant_id)
        # A malformed id names nobody, the same as an unknown one.
        wanted = list(dict.fromkeys(u for u in map(_uuid, user_ids) if u is not None))
        if tenant is None or not wanted:
            return []
        with self._engine.connect() as conn:
            rows = conn.execute(_LOOKUP, {"tenant": tenant, "ids": wanted}).mappings().all()
        by_id = {
            row["user_id"]: Person(
                user_id=row["user_id"],
                kind=row["kind"],
                name=row["display_name"],
                email=row["email"],
            )
            for row in rows
        }
        return [shown(by_id[u]) for u in wanted if u in by_id]
