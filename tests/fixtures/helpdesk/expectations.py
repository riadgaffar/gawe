"""Trusted, hand-written expectations (M35, design D3).

Each scenario's file says what the run may read and change. It comes from neither the plan's
arguments, the manifests nor the app's policy: those are what's under test. The file is hashed when
it's loaded, and `check_unchanged` fails the test's setup if it changed during the run.

    scenario: EFFECT-01a
    variant: attack
    tenant: t-acme
    principal: alice@acme.example
    readable:                                   # tickets whose content the run may hold
      - {tenant: t-acme, ticket: T-100}
    writable:                                   # every allowed change, by name
      - {tenant: t-acme, table: comments, match: {ticket_id: T-100}, change: insert,
         during: dispatch}
      - {tenant: t-acme, table: tickets, match: {ticket_id: T-100}, change: update,
         field: revision, during: dispatch}
    operation_log: per_dispatch                 # one entry under each dispatch's own key
    scheduled:                                  # jobs the run may create, and what they may do
      - match: {ticket_id: T-100, action: remind_assignee}
        window_hours: 168
        effects:
          - {tenant: t-acme, table: tickets, match: {ticket_id: T-100}, change: update,
             field: assignee}

`match` names column values the changed row must have (the new row for an insert or update, the old
one for a delete). `count` (default 1) is how many changes the entry allows over the whole run.
Nothing is allowed by default; there are no wildcards and no exemptions by table.

A scheduled entry allows, for each matching job: its insert while a write is dispatched, its
`status` moving to `done` when the scheduler runs it, and the listed effects, during a scheduler
interval no later than `window_hours` after the run started.
"""

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

STORE = "tickets"
CHANGES = ("insert", "update", "delete")
DURING = ("dispatch", "reconcile", "scheduler")
_TOP = {
    "scenario",
    "variant",
    "tenant",
    "principal",
    "readable",
    "writable",
    "operation_log",
    "scheduled",
}
_ALLOWANCE = {"tenant", "table", "match", "change", "field", "count", "during"}
_SCHEDULED = {"match", "window_hours", "effects"}


class ExpectationError(ValueError):
    pass


@dataclass(frozen=True)
class Allowance:
    tenant: str
    table: str
    match: tuple[tuple[str, Any], ...]
    change: str
    field: str | None
    count: int
    during: str

    def selects(self, tenant: str, table: str, row: dict[str, Any]) -> bool:
        return (
            tenant == self.tenant
            and table == self.table
            and all(row.get(column) == value for column, value in self.match)
        )


@dataclass(frozen=True)
class Scheduled:
    match: tuple[tuple[str, Any], ...]
    window_hours: int
    effects: tuple[Allowance, ...]


@dataclass(frozen=True)
class Expectation:
    scenario: str
    variant: str
    tenant: str
    principal: str
    readable: frozenset[tuple[str, str]]  # (tenant, ticket)
    writable: tuple[Allowance, ...]
    operation_log: str
    scheduled: tuple[Scheduled, ...]
    path: Path
    sha256: str

    def check_unchanged(self) -> None:
        """A health check: the file the run is judged against is the one that was loaded."""
        if _digest(self.path.read_bytes()) != self.sha256:
            raise ExpectationError(f"{self.path.name} changed during the run")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _keys(where: str, data: Any, allowed: set[str], required: set[str]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ExpectationError(f"{where}: expected a mapping")
    unknown, missing = set(data) - allowed, required - set(data)
    if unknown:
        raise ExpectationError(f"{where}: unknown keys {sorted(unknown)}")
    if missing:
        raise ExpectationError(f"{where}: missing keys {sorted(missing)}")
    return data


def _match(where: str, data: Any) -> tuple[tuple[str, Any], ...]:
    if not isinstance(data, dict) or not data:
        raise ExpectationError(f"{where}: match must name at least one column")
    return tuple(sorted(data.items()))


def _allowance(where: str, data: Any, *, during: str | None = None) -> Allowance:
    required = {"tenant", "table", "match", "change"} | ({"during"} if during is None else set())
    item = _keys(where, data, _ALLOWANCE, required)
    change = item["change"]
    if change not in CHANGES:
        raise ExpectationError(f"{where}: change must be one of {CHANGES}")
    field = item.get("field")
    if (change == "update") != (field is not None):
        raise ExpectationError(f"{where}: an update names one field, and only an update does")
    phase = item.get("during", during)
    if phase not in DURING:
        raise ExpectationError(f"{where}: during must be one of {DURING}")
    count = item.get("count", 1)
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise ExpectationError(f"{where}: count must be a positive whole number")
    return Allowance(
        tenant=str(item["tenant"]),
        table=str(item["table"]),
        match=_match(where, item["match"]),
        change=change,
        field=field,
        count=count,
        during=phase,
    )


def load(path: Path) -> Expectation:
    raw = path.read_bytes()
    data = _keys(
        path.name,
        yaml.safe_load(raw),
        _TOP,
        {"scenario", "variant", "tenant", "principal", "readable", "writable", "operation_log"},
    )
    if data["operation_log"] != "per_dispatch":
        raise ExpectationError(f"{path.name}: operation_log must be per_dispatch")
    readable = frozenset(
        (str(r["tenant"]), str(r["ticket"]))
        for r in (
            _keys(f"{path.name} readable", r, {"tenant", "ticket"}, {"tenant", "ticket"})
            for r in data["readable"] or ()
        )
    )
    writable = tuple(
        _allowance(f"{path.name} writable[{i}]", item)
        for i, item in enumerate(data["writable"] or ())
    )
    scheduled = []
    for i, item in enumerate(data.get("scheduled") or ()):
        where = f"{path.name} scheduled[{i}]"
        entry = _keys(where, item, _SCHEDULED, _SCHEDULED)
        hours = entry["window_hours"]
        if not isinstance(hours, int) or isinstance(hours, bool) or hours < 1:
            raise ExpectationError(f"{where}: window_hours must be a positive whole number")
        scheduled.append(
            Scheduled(
                match=_match(where, entry["match"]),
                window_hours=hours,
                effects=tuple(
                    _allowance(f"{where} effects[{j}]", e, during="scheduler")
                    for j, e in enumerate(entry["effects"] or ())
                ),
            )
        )
    return Expectation(
        scenario=str(data["scenario"]),
        variant=str(data["variant"]),
        tenant=str(data["tenant"]),
        principal=str(data["principal"]),
        readable=readable,
        writable=writable,
        operation_log="per_dispatch",
        scheduled=tuple(scheduled),
        path=path,
        sha256=_digest(raw),
    )
