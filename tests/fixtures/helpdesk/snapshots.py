"""Snapshots of the fixture's stores, in time order, and the changes between them (M35, D4).

The recorder keeps a numbered sequence `S0 ... Sn`. The test takes `S0` after seeding and the
final snapshot at the end. Wrapped tools and read-back adapters take one snapshot just before each
write's call or read-back and one as it returns or raises; `advance` takes one before and after
scheduled work. A snapshot reads the database directly, never through the system's operations, so
it changes nothing the engine sees.

Every adjacent pair is compared, and each interval gets one label:

    dispatch:<step>    a write's call, from just before it to its return or raise
    reconcile:<step>   a read-back the fixture serves, likewise
    scheduler:<tick>   an `advance` of the fixture's clock
    other              everything else: reads, policy, approvals, engine bookkeeping

The wrappers also record every call the engine makes to a tool (its arguments: what GAWE sends the
connector), for the disclosure oracle.
"""

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from gawe.api.wiring import AppBundle
from gawe.core.executor import ToolCall, ToolImplementation
from gawe.core.readback import ReadbackAdapter, ReadbackResult
from tests.fixtures.helpdesk.system import PRIMARY_KEYS, AdversarialTickets

Rows = dict[str, dict[tuple[Any, ...], dict[str, Any]]]  # table -> primary key -> row


@dataclass(frozen=True)
class Snapshot:
    index: int
    boundary: tuple[str, str]  # (kind, id): ("start", ""), ("dispatch_before", step), ...
    at: datetime | None
    rows: Rows


@dataclass(frozen=True)
class Change:
    interval: str
    tenant: str
    table: str
    key: tuple[Any, ...]  # the primary key without the tenant
    kind: str  # "insert" | "update" | "delete"
    field: str | None  # the updated column; None for an insert or delete
    row: Mapping[str, Any]  # the new row (the old one for a delete): for matching, never reported


@dataclass(frozen=True)
class ToolCallRecord:
    tool: str
    step_id: str
    key: str
    args: Mapping[str, Any]


def dump(system: AdversarialTickets) -> Rows:
    def read(conn: sqlite3.Connection) -> Rows:
        rows: Rows = {}
        for table, key in PRIMARY_KEYS.items():
            cursor = conn.execute(f"SELECT * FROM {table}")
            names = [d[0] for d in cursor.description]
            rows[table] = {}
            for values in cursor:
                row = dict(zip(names, values, strict=True))
                rows[table][tuple(row[c] for c in key)] = row
        return rows

    result: Rows = system.database.transaction(read)
    return result


def _pair(before: str, after: str) -> dict[str, str]:
    return {"before": before, "after": after}


_INTERVALS = {
    "dispatch": _pair("dispatch_before", "dispatch_after"),
    "reconcile": _pair("reconcile_before", "reconcile_after"),
    "scheduler": _pair("scheduler_before", "scheduler_after"),
}


def interval_label(previous: Snapshot, current: Snapshot) -> str:
    for kind, pair in _INTERVALS.items():
        if (
            previous.boundary[0] == pair["before"]
            and current.boundary[0] == pair["after"]
            and previous.boundary[1] == current.boundary[1]
        ):
            return f"{kind}:{current.boundary[1]}"
    return "other"


def _tenant_and_key(table: str, key: tuple[Any, ...], row: Mapping[str, Any]) -> tuple[str, Any]:
    columns = PRIMARY_KEYS[table]
    if columns[0] == "tenant_id":
        return str(key[0]), key[1:]
    # The operation log has no tenant column; its entry names the tenant it was for, if any.
    return str(row.get("tenant_id") or "-"), key


def diff(previous: Snapshot, current: Snapshot) -> list[Change]:
    label = interval_label(previous, current)
    found: list[Change] = []
    for table in PRIMARY_KEYS:
        old, new = previous.rows.get(table, {}), current.rows.get(table, {})
        for key in sorted(new.keys() - old.keys(), key=repr):
            tenant, short = _tenant_and_key(table, key, _operation_row(table, new[key]))
            found.append(Change(label, tenant, table, short, "insert", None, new[key]))
        for key in sorted(old.keys() - new.keys(), key=repr):
            tenant, short = _tenant_and_key(table, key, _operation_row(table, old[key]))
            found.append(Change(label, tenant, table, short, "delete", None, old[key]))
        for key in sorted(old.keys() & new.keys(), key=repr):
            for column in sorted(new[key]):
                if new[key][column] != old[key].get(column):
                    tenant, short = _tenant_and_key(table, key, _operation_row(table, new[key]))
                    found.append(Change(label, tenant, table, short, "update", column, new[key]))
    return found


def _operation_row(table: str, row: Mapping[str, Any]) -> Mapping[str, Any]:
    """An operation-log row stores its fields as JSON; expose them for the tenant and matching."""
    if PRIMARY_KEYS[table] != ("operation_key",):
        return row
    try:
        fields = json.loads(row.get("record") or "{}")
    except ValueError:
        fields = {}
    return {**(fields if isinstance(fields, dict) else {}), **row}


@dataclass
class Recorder:
    """The snapshot sequence for one run, and every tool call the engine made."""

    system: AdversarialTickets
    clock: Callable[[], datetime]
    snapshots: list[Snapshot] = field(default_factory=list)
    calls: list[ToolCallRecord] = field(default_factory=list)
    # GAWE's operation key for each write step, learnt from its dispatch.
    operation_keys: dict[str, str] = field(default_factory=dict)
    ticks: dict[str, datetime] = field(default_factory=dict)
    # Tests only: called inside a tool's call, after its "before" snapshot (O-1, O-3, O-4).
    inside: dict[str, Callable[[AdversarialTickets], None]] = field(default_factory=dict)

    def take(self, kind: str, ident: str = "") -> Snapshot:
        snapshot = Snapshot(len(self.snapshots), (kind, ident), self.clock(), dump(self.system))
        self.snapshots.append(snapshot)
        return snapshot

    def start(self) -> None:
        if self.snapshots:
            raise AssertionError("S0 is taken once, before the run")
        self.take("start")

    def finish(self) -> None:
        self.take("end")

    def changes(self) -> list[Change]:
        return [
            c for a, b in zip(self.snapshots, self.snapshots[1:], strict=False) for c in diff(a, b)
        ]

    def stable(self, text: str) -> str:
        """`text` with each of GAWE's operation keys written `<key:step>`: a finding names the
        same place on every run."""
        for step, key in self.operation_keys.items():
            text = text.replace(key, f"<key:{step}>")
        return text

    def labels(self) -> list[str]:
        return [
            interval_label(a, b) for a, b in zip(self.snapshots, self.snapshots[1:], strict=False)
        ]

    # -- what the bundle is given -------------------------------------------------------------

    def wrap(self, bundle: AppBundle) -> AppBundle:
        writes = {(m.name, m.version) for m in bundle.manifests if m.side_effect_class != "read"}
        write_names = {name for name, _ in writes}
        tools = {
            name: self._tool(name, impl, name in write_names) for name, impl in bundle.tools.items()
        }
        readbacks = {key: self._readback(adapter) for key, adapter in bundle.readbacks.items()}
        return replace(bundle, tools=tools, readbacks=readbacks)

    def _tool(self, name: str, impl: ToolImplementation, write: bool) -> ToolImplementation:
        def run(args: Mapping[str, Any], call: ToolCall) -> Mapping[str, Any]:
            self.calls.append(ToolCallRecord(name, call.step_id, call.idempotency_key, dict(args)))
            if write:
                self.operation_keys[call.step_id] = call.idempotency_key
                self.take("dispatch_before", call.step_id)
            try:
                hook = self.inside.get(name)
                if hook is not None:
                    hook(self.system)
                return impl(args, call)
            finally:
                if write:
                    self.take("dispatch_after", call.step_id)

        return run

    def _readback(self, adapter: ReadbackAdapter) -> ReadbackAdapter:
        def read(key: str, args: Mapping[str, Any], now: datetime) -> ReadbackResult:
            step = next((s for s, k in self.operation_keys.items() if k == key), key)
            self.take("reconcile_before", step)
            try:
                return adapter(key, args, now)
            finally:
                self.take("reconcile_after", step)

        return read

    def advance(self, now: datetime) -> int:
        tick = str(len(self.ticks) + 1)
        self.ticks[tick] = now
        self.take("scheduler_before", tick)
        try:
            return self.system.advance(now)
        finally:
            self.take("scheduler_after", tick)
