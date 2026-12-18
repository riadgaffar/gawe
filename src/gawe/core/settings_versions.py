"""Versions of a tenant's app settings (M30).

Each tenant and app has numbered versions that are never edited. Version 1 is seeded from the
settings file or the app's defaults; every later version is a proposal that names the version it
replaces. Only a version's state moves:

    proposed -> active | rejected | superseded,   active -> retired

At most one version is active. Activating a proposal retires its base in the same step, and is
refused if the base is no longer the active version (another change got there first). The
Postgres table enforces the same rules with a trigger (migration 0013).
"""

import threading
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import Field

from gawe.core.canonical import canonical_json, sha256_hex
from gawe.core.governed import DISPATCH_FENCED, Authorize, Fence, fence_holds
from gawe.core.models import FrozenModel

if TYPE_CHECKING:
    from gawe.core.maintenance import InMemoryMaintenanceStore

SettingsState = Literal["proposed", "active", "rejected", "superseded", "retired"]
APP_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
TRANSITIONS: Mapping[str, frozenset[str]] = {
    "proposed": frozenset({"active", "rejected", "superseded"}),
    "active": frozenset({"retired"}),
}
SETTLED = frozenset({"rejected", "superseded"})


class SettingsConflictError(Exception):
    """A version's state is not what the change needs. `code` says why: `base_moved` (the base
    is no longer active), `not_proposed`, or `not_found`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def settings_hash(settings: Mapping[str, Any]) -> str:
    return sha256_hex(canonical_json(dict(settings)))


class SettingsVersion(FrozenModel):
    tenant_id: str
    app: str = Field(pattern=APP_PATTERN)
    version: int = Field(ge=1)
    state: SettingsState
    settings: dict[str, Any]
    settings_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    base_version: int | None = None
    proposed_by: str | None = None
    decided_by: str | None = None
    run_id: str | None = None
    dry_run: dict[str, Any] | None = None
    created_at: datetime
    decided_at: datetime | None = None


def check_transition(old: str, new: str) -> None:
    if new not in TRANSITIONS.get(old, frozenset()):
        raise SettingsConflictError(
            "not_proposed" if old != "active" else "base_moved",
            f"a settings version cannot go from {old} to {new}",
        )


class SettingsVersionStore(Protocol):
    def seed(
        self, tenant_id: str, app: str, settings: Mapping[str, Any], *, now: datetime
    ) -> SettingsVersion:
        """Version 1, active, if the tenant has no version of the app yet. Returns the active
        version either way; seeding twice, or concurrently, writes one row."""
        ...

    def active(self, tenant_id: str, app: str) -> SettingsVersion | None: ...

    def get(self, tenant_id: str, app: str, version: int) -> SettingsVersion | None: ...

    def history(self, tenant_id: str, app: str) -> list[SettingsVersion]:
        """Every version, oldest first."""
        ...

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
        """A new proposal with the next number. The base must exist."""
        ...

    def record_run(self, tenant_id: str, app: str, version: int, run_id: str) -> SettingsVersion:
        """The run that applies the proposal; recorded once (the same run again is a no-op)."""
        ...

    def orphans(self, app: str, *, before: datetime) -> list[SettingsVersion]:
        """Proposals of `app`, in every tenant, made before `before` and still without a run."""
        ...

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
        """Retire the proposal's base and make the proposal active, together, in one
        transaction (M39 D6): the tenant lock, then the intent's lock, then the time, then the
        fence (`dispatch_fenced`), then `authorize`, which reads the proposer and the approver
        of the latest request (`proposer_lost`, `approver_lost`, `authority_unreadable`,
        `not_approved`) and names the approver. Raises `SettingsConflictError` with that code,
        `base_moved` if the base is no longer active or `not_proposed` if the version isn't a
        proposal, and nothing changes. Activating the version already active (a retried
        apply, under a fence that still holds) returns it unchanged."""
        ...

    def read_locked(self, tenant_id: str, app: str, version: int) -> SettingsVersion | None:
        """A version read under the tenant lock: any activation that held it has finished."""
        ...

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
        """End a proposal. Settling one already in that state is a no-op."""
        ...


class InMemorySettingsVersionStore:
    def __init__(self, jobs: "InMemoryMaintenanceStore | None" = None) -> None:
        self._versions: dict[tuple[str, str], list[SettingsVersion]] = {}
        self._lock = threading.Lock()  # every tenant's lock: one database
        # The write intents an activation is fenced against (M39 D6); set by the engine.
        self.jobs = jobs

    def _list(self, tenant_id: str, app: str) -> list[SettingsVersion]:
        return self._versions.setdefault((tenant_id, app), [])

    def _find(self, tenant_id: str, app: str, version: int) -> SettingsVersion:
        found = self.get(tenant_id, app, version)
        if found is None:
            raise SettingsConflictError("not_found", f"no version {version} of {app}")
        return found

    def _put(self, new: SettingsVersion) -> SettingsVersion:
        versions = self._list(new.tenant_id, new.app)
        versions[new.version - 1] = new
        return new

    def seed(
        self, tenant_id: str, app: str, settings: Mapping[str, Any], *, now: datetime
    ) -> SettingsVersion:
        with self._lock:
            versions = self._list(tenant_id, app)
            if not versions:
                versions.append(
                    SettingsVersion(
                        tenant_id=tenant_id,
                        app=app,
                        version=1,
                        state="active",
                        settings=dict(settings),
                        settings_sha256=settings_hash(settings),
                        created_at=now,
                    )
                )
            active = next((v for v in versions if v.state == "active"), None)
        if active is None:  # every version settled: impossible while version 1 is never settled
            raise SettingsConflictError("not_found", f"{app} has no active version")
        return active

    def active(self, tenant_id: str, app: str) -> SettingsVersion | None:
        return next((v for v in self._list(tenant_id, app) if v.state == "active"), None)

    def get(self, tenant_id: str, app: str, version: int) -> SettingsVersion | None:
        versions = self._list(tenant_id, app)
        return versions[version - 1] if 1 <= version <= len(versions) else None

    def history(self, tenant_id: str, app: str) -> list[SettingsVersion]:
        return list(self._list(tenant_id, app))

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
        with self._lock:
            versions = self._list(tenant_id, app)
            if not 1 <= base_version <= len(versions):
                raise SettingsConflictError("not_found", f"no version {base_version} of {app}")
            new = SettingsVersion(
                tenant_id=tenant_id,
                app=app,
                version=len(versions) + 1,
                state="proposed",
                settings=dict(settings),
                settings_sha256=settings_hash(settings),
                base_version=base_version,
                proposed_by=proposed_by,
                dry_run=dict(dry_run) if dry_run is not None else None,
                created_at=now,
            )
            versions.append(new)
            return new

    def orphans(self, app: str, *, before: datetime) -> list[SettingsVersion]:
        with self._lock:
            return [
                v
                for (_, name), versions in self._versions.items()
                if name == app
                for v in versions
                if v.state == "proposed" and v.run_id is None and v.created_at < before
            ]

    def record_run(self, tenant_id: str, app: str, version: int, run_id: str) -> SettingsVersion:
        with self._lock:
            old = self._find(tenant_id, app, version)
            if old.run_id == run_id:
                return old
            if old.run_id is not None:
                raise SettingsConflictError("not_proposed", "a version's run is recorded once")
            return self._put(old.model_copy(update={"run_id": run_id}))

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
        if self.jobs is None:
            raise SettingsConflictError(DISPATCH_FENCED, "no write intents to fence against")
        with self._lock, self.jobs.holding(fence.job_id) as job:
            if not fence_holds(job, fence, clock()):
                raise SettingsConflictError(DISPATCH_FENCED, "the apply's intent moved on")
            new = self._find(tenant_id, app, version)
            if new.state == "active":
                return new
            if new.state != "proposed":
                raise SettingsConflictError("not_proposed", f"version {version} is {new.state}")
            refused, approver = authorize()
            if refused is not None:
                raise SettingsConflictError(refused, "refused when applied")
            assert new.base_version is not None
            base = self._find(tenant_id, app, new.base_version)
            if base.state != "active":
                raise SettingsConflictError(
                    "base_moved", f"version {new.base_version} is no longer active"
                )
            self._put(base.model_copy(update={"state": "retired"}))
            return self._put(
                new.model_copy(
                    update={"state": "active", "decided_by": approver, "decided_at": clock()}
                )
            )

    def read_locked(self, tenant_id: str, app: str, version: int) -> SettingsVersion | None:
        with self._lock:  # an activation that held it has finished
            return self.get(tenant_id, app, version)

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
        with self._lock:
            old = self._find(tenant_id, app, version)
            if old.state == state:
                return old
            check_transition(old.state, state)
            return self._put(
                old.model_copy(update={"state": state, "decided_by": decided_by, "decided_at": now})
            )
