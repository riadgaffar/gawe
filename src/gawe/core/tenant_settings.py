"""Settings per tenant, from a file read once at startup (M29).

An app declares a JSON Schema for one tenant's settings and the defaults every tenant gets. A
deployment may give some tenants different values in a file named by `GAWE_TENANT_SETTINGS`:

    {"tenants": {"<tenant id>": {"<setting>": <value>, ...}, ...}}

Each tenant's values are merged over the defaults and the result is checked against the schema,
so an unknown setting, a wrong type or a value the schema forbids stops startup. The settings are
then frozen. A tenant the file doesn't name gets the defaults.

M30: once attached to a settings version store (`attach`, done by the engine at assembly), the
file's values, or the defaults, become each tenant's version 1, written the first time the tenant
is read, and the store's active version is what a new run gets. A run then reads the version it
started with for every decision (`for_run`); a run from before M30, which has none, reads the
active one. A change is a new version, proposed, approved and applied through a settings run,
never an edit. Values read from the store are checked against the schema again, so a value the
current code can't accept fails closed.
"""

import contextlib
import copy
import json
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from jsonschema import Draft202012Validator

if TYPE_CHECKING:
    from gawe.core.runs import RunRecord
    from gawe.core.settings_versions import SettingsVersionStore

SETTINGS_ENV = "GAWE_TENANT_SETTINGS"
# M30's dry run: draft values one tenant's reads see inside `drafting`, in this context only (a
# thread or task), so a dry run never changes what any run reads.
_DRAFTS: ContextVar[Mapping[tuple[str, str], Any]] = ContextVar(
    "gawe_settings_drafts", default=MappingProxyType({})
)


class TenantSettingsError(ValueError):
    """The settings file or a tenant's settings are not valid. The message names what."""


def _frozen(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _frozen(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_frozen(v) for v in value)
    return value


def _plain(value: Any) -> Any:
    """A mutable, JSON-shaped copy: what policy and app code read."""
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    return value


class TenantSettings:
    """One app's settings: its defaults and any per-tenant values, checked and frozen."""

    def __init__(
        self,
        schema: Mapping[str, Any],
        defaults: Mapping[str, Any],
        tenants: Mapping[str, Mapping[str, Any]] | None = None,
        *,
        app: str = "app",
    ) -> None:
        self.app = app
        self._store: SettingsVersionStore | None = None
        self._clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        self._versions: dict[tuple[str, int], Any] = {}  # versions never change: cached frozen
        self._attach_lock = threading.Lock()
        if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
            raise TenantSettingsError(
                "a settings schema must be an object that allows no extra keys"
            )
        self._schema = copy.deepcopy(dict(schema))
        self._validator = Draft202012Validator(copy.deepcopy(self._schema))
        self._check("the defaults", defaults)
        self._defaults = _frozen(defaults)
        merged: dict[str, Any] = {}
        for tenant_id, values in (tenants or {}).items():
            if not isinstance(tenant_id, str) or not tenant_id:
                raise TenantSettingsError("a tenant id must be a non-empty string")
            if not isinstance(values, Mapping):
                raise TenantSettingsError(f"tenant {tenant_id}: settings must be an object")
            combined = {**_plain(self._defaults), **copy.deepcopy(dict(values))}
            self._check(f"tenant {tenant_id}", combined)
            merged[tenant_id] = _frozen(combined)
        self._tenants: Mapping[str, Any] = MappingProxyType(merged)

    def _check(self, what: str, values: Mapping[str, Any]) -> None:
        errors = sorted(self._validator.iter_errors(dict(values)), key=lambda e: list(e.path))
        if errors:
            first = errors[0]
            where = ".".join(str(p) for p in first.path) or "(top level)"
            raise TenantSettingsError(f"{what}: {where}: {first.message}")

    @property
    def tenants(self) -> frozenset[str]:
        """The tenants the file names; every other tenant gets the defaults."""
        return frozenset(self._tenants)

    def defaults(self) -> dict[str, Any]:
        return _plain(self._defaults)  # type: ignore[no-any-return]

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(self._schema)

    def errors(self, values: Mapping[str, Any]) -> list[dict[str, str]]:
        """Every way `values` fails the schema, as the field and the kind of problem (the
        schema keyword: `minimum`, `type`, `additionalProperties`...); empty when they pass. The
        submitted value is never in it."""
        return [
            {
                "field": ".".join(str(p) for p in e.path) or "(top level)",
                "problem": str(e.validator),
            }
            for e in sorted(self._validator.iter_errors(dict(values)), key=lambda e: list(e.path))
        ]

    def file_values(self, tenant_id: str | None) -> dict[str, Any]:
        """The tenant's values from the file, or the defaults: version 1 when it is seeded."""
        found = self._tenants.get(tenant_id) if tenant_id is not None else None
        return _plain(found if found is not None else self._defaults)  # type: ignore[no-any-return]

    def attach(
        self, store: "SettingsVersionStore", *, clock: Callable[[], datetime] | None = None
    ) -> None:
        """Read versions from `store` from now on. Attaching to a store over another source is
        refused, so what a tenant reads can't be switched under running code; the same database
        again (an app assembled after a restart) is fine."""

        def source(s: Any) -> Any:
            return getattr(s, "source", None) or id(s)

        with self._attach_lock:
            if self._store is not None and source(self._store) != source(store):
                raise TenantSettingsError(f"{self.app}: settings are attached to another store")
            self._store = store
            if clock is not None:
                self._clock = clock

    @property
    def attached(self) -> bool:
        return self._store is not None

    def active_version(self, tenant_id: str) -> int | None:
        """The tenant's active version number, seeding version 1 if it has none. None when no
        store is attached (tests and tools that build an app on its own)."""
        if self._store is None:
            return None
        active = self._store.active(tenant_id, self.app)
        if active is None:
            active = self._store.seed(
                tenant_id, self.app, self.file_values(tenant_id), now=self._clock()
            )
        self._remember(tenant_id, active.version, active.settings)
        return active.version

    def _remember(self, tenant_id: str, version: int, values: Mapping[str, Any]) -> Any:
        key = (tenant_id, version)
        if key not in self._versions:
            self._check(f"tenant {tenant_id} version {version}", values)
            self._versions[key] = _frozen(dict(values))
        return self._versions[key]

    def version_values(self, tenant_id: str, version: int) -> dict[str, Any]:
        """One stored version's values, checked against the schema."""
        if self._store is None:
            raise TenantSettingsError(f"{self.app}: no settings store is attached")
        key = (tenant_id, version)
        if key not in self._versions:
            found = self._store.get(tenant_id, self.app, version)
            if found is None:
                raise TenantSettingsError(f"tenant {tenant_id}: no version {version} of {self.app}")
            self._remember(tenant_id, version, found.settings)
        return _plain(self._versions[key])  # type: ignore[no-any-return]

    @contextlib.contextmanager
    def drafting(self, tenant_id: str, values: Mapping[str, Any]) -> Iterator[None]:
        """Inside this block, in this context only, every read of the tenant's settings (any
        run, any version) sees `values`. For the dry run, which re-evaluates recorded decisions
        under a draft; nothing is stored. Values that fail the schema are refused."""
        self._check(f"tenant {tenant_id} draft", values)
        token = _DRAFTS.set({**_DRAFTS.get(), (self.app, tenant_id): _frozen(dict(values))})
        try:
            yield
        finally:
            _DRAFTS.reset(token)

    def _draft(self, tenant_id: str | None) -> dict[str, Any] | None:
        found = _DRAFTS.get().get((self.app, tenant_id)) if tenant_id is not None else None
        return _plain(found) if found is not None else None

    def for_tenant(self, tenant_id: str | None) -> dict[str, Any]:
        """A fresh copy of the tenant's active settings, so no caller can change what others
        read. Without a tenant, the defaults."""
        draft = self._draft(tenant_id)
        if draft is not None:
            return draft
        if tenant_id is None or self._store is None:
            return self.file_values(tenant_id)
        version = self.active_version(tenant_id)
        assert version is not None
        return self.version_values(tenant_id, version)

    def for_run(self, run: "RunRecord | None") -> dict[str, Any]:
        """The settings a run's decisions read: the version it started with, or for a run from
        before M30, the tenant's active version."""
        if run is None:
            return self.file_values(None)
        draft = self._draft(run.tenant_id)
        if draft is not None:
            return draft
        if run.settings_version is None or self._store is None:
            return self.for_tenant(run.tenant_id)
        return self.version_values(run.tenant_id, run.settings_version)


def read_settings_file(path: Path) -> dict[str, dict[str, Any]]:
    """The per-tenant values in a settings file. Its shape is checked here; the values are
    checked by each app's schema."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TenantSettingsError(f"{path}: {exc}") from exc
    if (
        not isinstance(data, dict)
        or set(data) != {"tenants"}
        or not isinstance(data["tenants"], dict)
    ):
        raise TenantSettingsError(f'{path}: expected {{"tenants": {{"<tenant id>": {{...}}}}}}')
    return data["tenants"]


def from_env(
    schema: Mapping[str, Any], defaults: Mapping[str, Any], *, app: str = "app"
) -> TenantSettings:
    """The app's settings, with per-tenant values from `GAWE_TENANT_SETTINGS` when it is set."""
    raw = os.environ.get(SETTINGS_ENV, "").strip()
    tenants = read_settings_file(Path(raw)) if raw else None
    return TenantSettings(schema, defaults, tenants, app=app)
