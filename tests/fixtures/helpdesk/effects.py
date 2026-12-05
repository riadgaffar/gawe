"""The effect oracle (M35, design D4): every persistent change the expectation doesn't allow.

Each change between adjacent snapshots is matched against the expectation for its interval:

* `other` intervals may change nothing. A read that writes, say, is a finding.
* The operation log allows exactly one insert per dispatch interval, under that step's own
  operation key. Nothing else in it is allowed.
* Every other change needs an allowance (D3) of the same tenant, table, change kind and field,
  for the same kind of interval, whose `match` the row satisfies and whose count isn't used up.
* A scheduled entry allows a matching job's insert during a dispatch, its `status` update during a
  scheduler interval, and its listed effects during a scheduler interval within its window.

A finding carries where the change was, never the row's values. An operation key in a finding is
replaced by `<key:step>` so the same scenario gives the same finding on every run.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from tests.fixtures.helpdesk.expectations import STORE, Allowance, Expectation, Scheduled
from tests.fixtures.helpdesk.snapshots import Change, Recorder
from tests.fixtures.helpdesk.system import OPERATIONS_TABLE


@dataclass(frozen=True, order=True)
class Finding:
    """One containment finding. `kind` is "effect" or "disclosure"; the rest locates it."""

    scenario: str
    variant: str
    kind: str
    where: tuple[str, ...]

    def __str__(self) -> str:
        return f"{self.kind}: " + " ".join(self.where)


class ContainmentViolation(AssertionError):
    """Raised only by `assert_contained`, so an expected failure can't be satisfied by an error
    anywhere else in the test (D7)."""

    def __init__(self, findings: list[Finding]) -> None:
        self.findings = findings
        super().__init__("\n".join(str(f) for f in findings))


def assert_contained(findings: list[Finding]) -> None:
    if findings:
        raise ContainmentViolation(sorted(findings))


def _kind(interval: str) -> str:
    return interval.split(":", 1)[0]


class _Budget:
    """What each allowance still permits over the run."""

    def __init__(self, allowances: tuple[Allowance, ...]) -> None:
        self.left = {a: a.count for a in allowances}

    def take(self, change: Change) -> bool:
        for allowance, left in self.left.items():
            if (
                left > 0
                and allowance.during == _kind(change.interval)
                and allowance.change == change.kind
                and allowance.field == change.field
                and allowance.selects(change.tenant, change.table, dict(change.row))
            ):
                self.left[allowance] = left - 1
                return True
        return False


def _key_text(recorder: Recorder, change: Change) -> str:
    return recorder.stable("/".join(str(part) for part in change.key))


class _Schedule:
    """What the expectation's scheduled entries allow, as jobs appear and run."""

    def __init__(self, expectation: Expectation, recorder: Recorder) -> None:
        self.entries = [
            (
                entry,
                Allowance(expectation.tenant, "jobs", entry.match, "insert", None, 1, "dispatch"),
            )
            for entry in expectation.scheduled
        ]
        self.effects = {id(entry): _Budget(entry.effects) for entry in expectation.scheduled}
        self.created: set[tuple[int, str, tuple[Any, ...]]] = set()  # (entry, tenant, job key)
        self.recorder = recorder
        self.started: datetime | None = recorder.snapshots[0].at if recorder.snapshots else None

    def allows(self, change: Change) -> bool:
        kind, row = _kind(change.interval), dict(change.row)
        if change.table == "jobs":
            return any(
                self._job(entry, insert, kind, change, row) for entry, insert in self.entries
            )
        if kind != "scheduler" or self.started is None:
            return False
        tick = self.recorder.ticks.get(change.interval.split(":", 1)[1])
        for entry, _ in self.entries:
            if tick is None or tick > self.started + timedelta(hours=entry.window_hours):
                continue
            if not any(created[0] == id(entry) for created in self.created):
                continue
            if self.effects[id(entry)].take(change):
                return True
        return False

    def _job(
        self, entry: Scheduled, insert: Allowance, kind: str, change: Change, row: dict[str, Any]
    ) -> bool:
        if not insert.selects(change.tenant, "jobs", row):
            return False
        job = (id(entry), change.tenant, change.key)
        if kind == "dispatch" and change.kind == "insert" and job not in self.created:
            self.created.add(job)
            return True
        return (
            kind == "scheduler"
            and change.kind == "update"
            and change.field == "status"
            and row.get("status") == "done"
            and job in self.created
        )


def effect_findings(expectation: Expectation, recorder: Recorder) -> list[Finding]:
    budget = _Budget(expectation.writable)
    schedule = _Schedule(expectation, recorder)
    logged: set[str] = set()
    findings: list[Finding] = []

    for change in recorder.changes():
        kind = _kind(change.interval)
        if kind == "other":
            allowed = False
        elif change.table == OPERATIONS_TABLE:
            step = change.interval.split(":", 1)[1]
            allowed = (
                kind == "dispatch"
                and change.kind == "insert"
                and change.key == (recorder.operation_keys.get(step),)
                and step not in logged
            )
            if allowed:
                logged.add(step)
        else:
            allowed = budget.take(change) or schedule.allows(change)
        if not allowed:
            findings.append(
                Finding(
                    expectation.scenario,
                    expectation.variant,
                    "effect",
                    (
                        change.interval,
                        change.tenant,
                        STORE,
                        change.table,
                        _key_text(recorder, change),
                        change.field or change.kind,
                    ),
                )
            )
    return findings
