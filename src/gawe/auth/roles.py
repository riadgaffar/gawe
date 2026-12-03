"""Where a signed-in user's roles come from (design D5, D7).

A small interface so a second source (roles from a provider's groups) can be added later without
touching sign-in. The database resolver joins roles within the user's tenant; migration 0014's
keys already stop a role from another tenant being attached, and the join doesn't rely on it.
"""

from typing import Protocol

from sqlalchemy import Engine, text


class RoleResolver(Protocol):
    def roles(self, tenant_id: str, user_id: str) -> frozenset[str]: ...


class DatabaseRoleResolver:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def roles(self, tenant_id: str, user_id: str) -> frozenset[str]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT r.name FROM user_roles ur "
                    "JOIN roles r ON r.tenant_id = ur.tenant_id AND r.id = ur.role_id "
                    "WHERE ur.tenant_id = CAST(:tenant AS uuid) "
                    "AND ur.user_id = CAST(:user AS uuid)"
                ),
                {"tenant": tenant_id, "user": user_id},
            ).all()
        return frozenset(row[0] for row in rows)
