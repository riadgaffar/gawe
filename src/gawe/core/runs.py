"""Run records and their store.

A run holds what the orchestrator needs to continue after a restart: who is acting, the
objective, the validated plan, the policy decisions already made (the executor needs the exact
signed decision after a human approves), and findings from the Reader. The raw document is held
only until it has been read, then dropped.

Status changes are compare-and-set and follow the run state machine.
"""

import threading
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import Field, model_validator

from gawe.core.models import FrozenModel, Plan, PolicyDecision
from gawe.core.sources import DocumentRef
from gawe.core.statemachine import RUN_TERMINAL, RunStatus, check_run_transition

ModelMode = Literal["honest", "fooled"]
MODEL_MODES: tuple[ModelMode, ...] = ("honest", "fooled")

_UPDATABLE = frozenset(
    {
        "plan",
        "plan_version",
        "planner_model",
        "findings_schema_id",
        "findings",
        "document",
        "decisions",
        "error",
        "completed_at",
        "cancel_requested_at",
        "cancel_requested_by",
        "finalized_at",
    }
)
# Set once and never changed (M39 D7): a registered cancel, and the run's "finished" mark.
_SET_ONCE = ("cancel_requested_at", "cancel_requested_by", "finalized_at")


def check_update_fields(updates: Mapping[str, Any]) -> None:
    """Only these fields may change through a store; status changes only via `transition`."""
    unknown = set(updates) - _UPDATABLE
    if unknown:
        raise ValueError(f"cannot update fields: {sorted(unknown)}")


def check_set_once(current: "RunRecord", changed: "RunRecord") -> None:
    """A cancel is registered once and a run is finished once; both stores enforce it."""
    for name in _SET_ONCE:
        before = getattr(current, name)
        if before is not None and getattr(changed, name) != before:
            raise ValueError(f"{name} is set once")


class RunNotFoundError(KeyError):
    pass


class StaleRunError(Exception):
    """The run's status is not what the caller expected."""


SOURCE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"


class RunRecord(FrozenModel):
    run_id: str
    tenant_id: str
    acting_user_id: str
    roles: tuple[str, ...] = ()
    objective: str
    profile: str
    status: RunStatus = RunStatus.CREATED
    document: str | None = None
    # The record the document came from (an IT-access ticket), when the profile has a source.
    # Set once at creation; the server fetched the document from it.
    source_id: str | None = Field(default=None, pattern=SOURCE_ID_PATTERN)
    # M37: which version of the source's document the run read (ids, hash, marks; no text).
    # Set once at creation, with `source_id`.
    document_ref: DocumentRef | None = None
    # M29: how the scripted demo model behaves for this run, when the API runs it. Set once at
    # creation; a run under a real model has none.
    model_mode: ModelMode | None = None
    # M30: the tenant's settings version this run reads for every decision. Set once at
    # creation; a run from before M30 has none and reads the active version.
    settings_version: int | None = Field(default=None, ge=1)
    findings_schema_id: str | None = None
    findings: dict[str, Any] | None = None
    plan: Plan | None = None
    plan_version: int = 0
    planner_model: str | None = None
    decisions: dict[str, PolicyDecision] = Field(default_factory=dict)
    error: str | None = None
    created_at: datetime
    completed_at: datetime | None = None
    # M39 D7: a cancel is registered when it commits, by whom, and the run is finished (every
    # bookkeeping write done) only when `finalized_at` is set, last, on a terminal run.
    cancel_requested_at: datetime | None = None
    cancel_requested_by: str | None = Field(default=None, min_length=1, max_length=128)
    finalized_at: datetime | None = None

    @model_validator(mode="after")
    def _cancel_and_finish(self) -> "RunRecord":
        if (self.cancel_requested_at is None) != (self.cancel_requested_by is None):
            raise ValueError("a registered cancel has a time and a requester")
        if self.finalized_at is not None and self.status not in RUN_TERMINAL:
            raise ValueError("only a terminal run is finished")
        return self


class RunStore(Protocol):
    def add(self, run: RunRecord) -> None: ...

    def get(self, run_id: str) -> RunRecord: ...

    def list_for_tenant(
        self, tenant_id: str, *, limit: int = 50, acting_user_id: str | None = None
    ) -> list[RunRecord]:
        """The tenant's runs, newest first; with `acting_user_id`, only the runs that user
        started, filtered before the limit (M32: a service sees only its own runs)."""
        ...

    def list_by_status(
        self, statuses: Collection[RunStatus], *, limit: int = 200
    ) -> list[RunRecord]:
        """Runs in any of the given statuses across all tenants, oldest first (for recovery)."""
        ...

    def unfinished(
        self, *, limit: int = 200, after: tuple[datetime, str] | None = None
    ) -> list[RunRecord]:
        """Runs to finish (M39 D7), across tenants, oldest first: those with a cancel registered
        that aren't terminal, and terminal runs without `finalized_at`. `after` pages: only runs
        ordered after that (created_at, run_id)."""
        ...

    def tenant_ids(self) -> list[str]:
        """Every tenant that has a run (the daily review schedules one job for each)."""
        ...

    def transition(
        self, run_id: str, *, expected: RunStatus, to: RunStatus, **updates: Any
    ) -> RunRecord:
        """Atomically change status (and optionally other fields) if the status is `expected`."""
        ...

    def update(self, run_id: str, **updates: Any) -> RunRecord:
        """Change non-status fields."""
        ...


class InMemoryRunStore:
    def __init__(self) -> None:
        self._runs: dict[str, RunRecord] = {}
        self._lock = threading.Lock()

    def add(self, run: RunRecord) -> None:
        if run.cancel_requested_at is not None or run.finalized_at is not None:
            raise ValueError("a run is added live; a cancel or finish is recorded by update()")
        with self._lock:
            if run.run_id in self._runs:
                raise ValueError(f"run {run.run_id} already exists")
            self._runs[run.run_id] = run

    def get(self, run_id: str) -> RunRecord:
        with self._lock:
            try:
                return self._runs[run_id]
            except KeyError:
                raise RunNotFoundError(f"no run {run_id}") from None

    def list_for_tenant(
        self, tenant_id: str, *, limit: int = 50, acting_user_id: str | None = None
    ) -> list[RunRecord]:
        with self._lock:
            mine = [
                r
                for r in self._runs.values()
                if r.tenant_id == tenant_id
                and (acting_user_id is None or r.acting_user_id == acting_user_id)
            ]
        return sorted(mine, key=lambda r: r.created_at, reverse=True)[:limit]

    def list_by_status(
        self, statuses: Collection[RunStatus], *, limit: int = 200
    ) -> list[RunRecord]:
        wanted = set(statuses)
        with self._lock:
            found = [r for r in self._runs.values() if r.status in wanted]
        return sorted(found, key=lambda r: r.created_at)[:limit]

    def unfinished(
        self, *, limit: int = 200, after: tuple[datetime, str] | None = None
    ) -> list[RunRecord]:
        with self._lock:
            found = [
                r
                for r in self._runs.values()
                if (
                    (r.status in RUN_TERMINAL and r.finalized_at is None)
                    or (r.status not in RUN_TERMINAL and r.cancel_requested_at is not None)
                )
                and (after is None or (r.created_at, r.run_id) > after)
            ]
        return sorted(found, key=lambda r: (r.created_at, r.run_id))[:limit]

    def tenant_ids(self) -> list[str]:
        with self._lock:
            return sorted({r.tenant_id for r in self._runs.values()})

    def transition(
        self, run_id: str, *, expected: RunStatus, to: RunStatus, **updates: Any
    ) -> RunRecord:
        check_run_transition(expected, to)
        check_update_fields(updates)
        return self._change(run_id, expected, {**updates, "status": to})

    def update(self, run_id: str, **updates: Any) -> RunRecord:
        """Change non-status fields. Status only ever changes through `transition`."""
        check_update_fields(updates)
        return self._change(run_id, None, updates)

    def _change(
        self, run_id: str, expected: RunStatus | None, updates: dict[str, Any]
    ) -> RunRecord:
        with self._lock:
            try:
                current = self._runs[run_id]
            except KeyError:
                raise RunNotFoundError(f"no run {run_id}") from None
            if expected is not None and current.status is not expected:
                raise StaleRunError(
                    f"run {run_id} is {current.status.value}, expected {expected.value}"
                )
            changed = RunRecord(**{**current.model_dump(), **updates})
            check_set_once(current, changed)
            if "plan" in updates and (
                changed.plan is None or changed.plan_version <= current.plan_version
            ):
                raise ValueError("a new plan needs a plan_version higher than the current one")
            self._runs[run_id] = changed
            return changed
