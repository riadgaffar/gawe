"""Who still holds authority, read from `users` and `user_roles` (M39 design D1), for OIDC mode.

One read per person: their status and their current roles within the tenant. A malformed id,
or one the tenant doesn't have, names no one (`None`), which the check treats as a loss. A
database error propagates, which the check treats as unreadable.
"""

import uuid
from typing import Any

from sqlalchemy import text

from gawe.core.authority import Standing

_STANDING = text(
    "SELECT u.status, "
    "coalesce(array_agg(r.name) FILTER (WHERE r.name IS NOT NULL), '{}') AS roles "
    "FROM users u LEFT JOIN user_roles ur ON ur.tenant_id = u.tenant_id AND ur.user_id = u.id "
    "LEFT JOIN roles r ON r.tenant_id = ur.tenant_id AND r.id = ur.role_id "
    "WHERE u.tenant_id = CAST(:tenant AS uuid) AND u.id = CAST(:user AS uuid) GROUP BY u.id"
)


def _uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None


class PostgresAuthority:
    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def standing(self, tenant_id: str, user_id: str) -> Standing | None:
        tenant, user = _uuid(tenant_id), _uuid(user_id)
        if tenant is None or user is None:
            return None
        with self._engine.connect() as conn:
            row = conn.execute(_STANDING, {"tenant": tenant, "user": user}).mappings().first()
        if row is None:
            return None
        return Standing(row["status"] == "active", frozenset(row["roles"]))
