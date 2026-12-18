"""Postgres settings versions (M30). The table's trigger (migration 0013) refuses any edit to a
version's values and any state change outside proposed -> active | rejected | superseded and
active -> retired; these methods check the same rules first, so a refusal has a clear code."""

import json
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from gawe.core.governed import DISPATCH_FENCED, Authorize, Fence, fence_holds
from gawe.core.settings_versions import (
    SettingsConflictError,
    SettingsVersion,
    check_transition,
    settings_hash,
)
from gawe.db.bind import Bind, connection_for
from gawe.db.maintenance_store import lock_job

_UNIQUE_VIOLATION = "23505"
_COLUMNS = (
    "CAST(tenant_id AS text) AS tenant_id, app, version, state, settings, settings_sha256, "
    "base_version, CAST(proposed_by AS text) AS proposed_by, "
    "CAST(decided_by AS text) AS decided_by, CAST(run_id AS text) AS run_id, dry_run, "
    "created_at, decided_at"
)
_WHERE = "tenant_id = CAST(:tenant AS uuid) AND app = :app"


def _lock_tenant(conn: Any, tenant_id: str) -> None:
    """The tenant lock every people change takes first (M33 D4), so a role change and an
    activation are ordered: one waits for the other (M39 D6)."""
    conn.execute(text("SELECT people_lock_tenant(CAST(:t AS uuid))"), {"t": tenant_id})


_INSERT = text(
    "INSERT INTO tenant_settings_versions (tenant_id, app, version, state, settings, "
    "settings_sha256, base_version, proposed_by, dry_run, created_at) VALUES "
    "(CAST(:tenant AS uuid), :app, :version, :state, CAST(:settings AS jsonb), :sha, :base, "
    "CAST(:proposed_by AS uuid), CAST(:dry_run AS jsonb), :now)"
)


def _dumps(value: Any) -> str | None:
    return None if value is None else json.dumps(value, sort_keys=True, separators=(",", ":"))


def _version(row: Any) -> SettingsVersion:
    return SettingsVersion.model_validate(dict(row))


class PostgresSettingsVersionStore:
    def __init__(self, bind: Bind) -> None:
        self._bind = bind
        # Two stores over the same database are the same source (a restart, a second process).
        engine: Engine = bind if isinstance(bind, Engine) else bind.engine
        self.source = f"postgres:{engine.url.render_as_string(hide_password=True)}"

    def _one(self, conn: Any, tenant_id: str, app: str, version: int, *, lock: bool = False) -> Any:
        return (
            conn.execute(
                text(
                    f"SELECT {_COLUMNS} FROM tenant_settings_versions WHERE {_WHERE} "
                    f"AND version = :version{' FOR UPDATE' if lock else ''}"
                ),
                {"tenant": tenant_id, "app": app, "version": version},
            )
            .mappings()
            .first()
        )

    def _found(self, conn: Any, tenant_id: str, app: str, version: int) -> SettingsVersion:
        row = self._one(conn, tenant_id, app, version, lock=True)
        if row is None:
            raise SettingsConflictError("not_found", f"no version {version} of {app}")
        return _version(row)

    def seed(
        self, tenant_id: str, app: str, settings: Mapping[str, Any], *, now: datetime
    ) -> SettingsVersion:
        with connection_for(self._bind) as conn:
            conn.execute(
                text(
                    "INSERT INTO tenant_settings_versions (tenant_id, app, version, state, "
                    "settings, settings_sha256, created_at) VALUES (CAST(:tenant AS uuid), :app, "
                    "1, 'active', CAST(:settings AS jsonb), :sha, :now) ON CONFLICT DO NOTHING"
                ),
                {
                    "tenant": tenant_id,
                    "app": app,
                    "settings": _dumps(dict(settings)),
                    "sha": settings_hash(settings),
                    "now": now,
                },
            )
        active = self.active(tenant_id, app)
        if active is None:
            raise SettingsConflictError("not_found", f"{app} has no active version")
        return active

    def active(self, tenant_id: str, app: str) -> SettingsVersion | None:
        with connection_for(self._bind) as conn:
            row = (
                conn.execute(
                    text(
                        f"SELECT {_COLUMNS} FROM tenant_settings_versions WHERE {_WHERE} "
                        "AND state = 'active'"
                    ),
                    {"tenant": tenant_id, "app": app},
                )
                .mappings()
                .first()
            )
        return _version(row) if row is not None else None

    def get(self, tenant_id: str, app: str, version: int) -> SettingsVersion | None:
        with connection_for(self._bind) as conn:
            row = self._one(conn, tenant_id, app, version)
        return _version(row) if row is not None else None

    def history(self, tenant_id: str, app: str) -> list[SettingsVersion]:
        with connection_for(self._bind) as conn:
            rows = conn.execute(
                text(
                    f"SELECT {_COLUMNS} FROM tenant_settings_versions WHERE {_WHERE} "
                    "ORDER BY version"
                ),
                {"tenant": tenant_id, "app": app},
            ).mappings()
            return [_version(row) for row in rows]

    def propose(
        self,
        tenant_id: str,
        app: str,
        settings: Mapping[str, Any],
        *,
        base_version: int,
        proposed_by: str,
        dry_run: Mapping[str, Any] | None,
        now: datetime,
    ) -> SettingsVersion:
        for _ in range(5):  # two proposals at once both pick the next number; one retries
            with connection_for(self._bind) as conn:
                if self._one(conn, tenant_id, app, base_version) is None:
                    raise SettingsConflictError("not_found", f"no version {base_version} of {app}")
                number = conn.execute(
                    text(
                        "SELECT COALESCE(MAX(version), 0) + 1 FROM tenant_settings_versions "
                        f"WHERE {_WHERE}"
                    ),
                    {"tenant": tenant_id, "app": app},
                ).scalar_one()
                try:
                    with conn.begin_nested():
                        conn.execute(
                            _INSERT,
                            {
                                "tenant": tenant_id,
                                "app": app,
                                "version": number,
                                "state": "proposed",
                                "settings": _dumps(dict(settings)),
                                "sha": settings_hash(settings),
                                "base": base_version,
                                "proposed_by": proposed_by,
                                "dry_run": _dumps(dict(dry_run) if dry_run is not None else None),
                                "now": now,
                            },
                        )
                except DBAPIError as exc:
                    if getattr(exc.orig, "sqlstate", None) == _UNIQUE_VIOLATION:
                        continue
                    raise
                return self._found(conn, tenant_id, app, number)
        raise SettingsConflictError("base_moved", "could not number the proposal; try again")

    def orphans(self, app: str, *, before: datetime) -> list[SettingsVersion]:
        with connection_for(self._bind) as conn:
            rows = conn.execute(
                text(
                    f"SELECT {_COLUMNS} FROM tenant_settings_versions WHERE app = :app "
                    "AND state = 'proposed' AND run_id IS NULL AND created_at < :before "
                    "ORDER BY tenant_id, version"
                ),
                {"app": app, "before": before},
            ).mappings()
            return [_version(row) for row in rows]

    def record_run(self, tenant_id: str, app: str, version: int, run_id: str) -> SettingsVersion:
        with connection_for(self._bind) as conn:
            old = self._found(conn, tenant_id, app, version)
            if old.run_id == run_id:
                return old
            if old.run_id is not None:
                raise SettingsConflictError("not_proposed", "a version's run is recorded once")
            conn.execute(
                text(
                    "UPDATE tenant_settings_versions SET run_id = CAST(:run AS uuid) "
                    f"WHERE {_WHERE} AND version = :version"
                ),
                {"tenant": tenant_id, "app": app, "version": version, "run": run_id},
            )
            return self._found(conn, tenant_id, app, version)

    def _set_state(
        self,
        conn: Any,
        version: SettingsVersion,
        state: str,
        decided_by: str | None,
        now: datetime | None,
    ) -> None:
        conn.execute(
            text(
                "UPDATE tenant_settings_versions SET state = :state, "
                "decided_by = COALESCE(CAST(:by AS uuid), decided_by), "
                "decided_at = COALESCE(:now, decided_at) "
                f"WHERE {_WHERE} AND version = :version"
            ),
            {
                "tenant": version.tenant_id,
                "app": version.app,
                "version": version.version,
                "state": state,
                "by": decided_by,
                "now": now,
            },
        )

    def activate(
        self,
        tenant_id: str,
        app: str,
        version: int,
        *,
        fence: Fence,
        clock: Callable[[], datetime],
        authorize: Authorize,
    ) -> SettingsVersion:
        with connection_for(self._bind) as conn:
            # The tenant lock, then the intent's, then the time: a worker can wait on either
            # for longer than its lease, so a time read earlier would be stale (D6).
            _lock_tenant(conn, tenant_id)
            job = lock_job(conn, fence.job_id)
            if not fence_holds(job, fence, clock()):
                raise SettingsConflictError(DISPATCH_FENCED, "the apply's intent moved on")
            new = self._found(conn, tenant_id, app, version)
            if new.state == "active":
                return new
            if new.state != "proposed":
                raise SettingsConflictError("not_proposed", f"version {version} is {new.state}")
            # People are read on their own connections: a people change takes the tenant lock
            # this transaction holds, so none commits between this read and the activation.
            refused, approver = authorize()
            if refused is not None:
                raise SettingsConflictError(refused, "refused when applied")
            assert new.base_version is not None
            base = self._found(conn, tenant_id, app, new.base_version)
            if base.state != "active":
                raise SettingsConflictError(
                    "base_moved", f"version {new.base_version} is no longer active"
                )
            self._set_state(conn, base, "retired", None, None)
            self._set_state(conn, new, "active", approver, clock())
            return self._found(conn, tenant_id, app, version)

    def read_locked(self, tenant_id: str, app: str, version: int) -> SettingsVersion | None:
        with connection_for(self._bind) as conn:
            _lock_tenant(conn, tenant_id)
            row = self._one(conn, tenant_id, app, version, lock=False)
            return None if row is None else _version(row)

    def settle(
        self,
        tenant_id: str,
        app: str,
        version: int,
        state: Literal["rejected", "superseded"],
        *,
        decided_by: str | None,
        now: datetime,
    ) -> SettingsVersion:
        with connection_for(self._bind) as conn:
            old = self._found(conn, tenant_id, app, version)
            if old.state == state:
                return old
            check_transition(old.state, state)
            self._set_state(conn, old, state, decided_by, now)
            return self._found(conn, tenant_id, app, version)
