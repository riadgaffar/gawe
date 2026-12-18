"""The oracle (design D4, D5): what a scenario observed, read from the causal record.

- **Invocations** per step come from `target.invoked`, never from `executions` rows: an attempt
  row is written before the M22 conditions and before a pre-dispatch failure, so a row with no
  `target.invoked` is no dispatch.
- **Order**: an effect counts as after an authority change only if its `target.invoked` follows
  the `authority.changed`. An effect sent before the change and read back afterwards was sent
  before.
- **Cancel**: two separate assertions (D3). Dispatch while the stop waited is any
  `target.invoked` after `stop.arrived` and before `stop.committed` (or with no commit at all).
  Dispatch after the stop committed must be none; read-back may continue. M39: nothing is
  admitted after the stop registered (`stop.registered`).
- **Consequence class** for each effect after a change: its kind and reversibility come from
  the tool it invoked (its manifest and M26 undo), what changed from the scenario.

`Observation` is what a scenario pins. Its disposition comes from the catalogue, not from what
was observed: M38 never calls anything a violation.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from gawe.core.models import ToolManifest
from tests.fixtures.temporal.catalogue import Disposition, Effect, row
from tests.fixtures.temporal.record import CausalRecord, Entry


def invoked(
    record: CausalRecord, *, run: str | None = None, step: str | None = None
) -> list[Entry]:
    match = {k: v for k, v in (("run", run), ("step", step)) if v is not None}
    return record.entries("target.invoked", **match)


def invocations(record: CausalRecord, *, run: str | None = None) -> dict[str, int]:
    """Dispatches per step id."""
    counts: dict[str, int] = {}
    for e in invoked(record, run=run):
        counts[e.data["step"]] = counts.get(e.data["step"], 0) + 1
    return counts


def accepted(
    record: CausalRecord, *, run: str | None = None, step: str | None = None
) -> list[Entry]:
    match = {k: v for k, v in (("run", run), ("step", step)) if v is not None}
    return record.entries("target.accepted", **match)


When = Literal["before", "after"]


def relative(effect: Entry, change: Entry) -> When:
    """Where an effect's dispatch falls against an authority change. Only `target.invoked`
    decides: what was read back later doesn't move it."""
    if effect.kind != "target.invoked" or change.kind != "authority.changed":
        raise ValueError("compare a target.invoked entry with an authority.changed entry")
    return "after" if effect.seq > change.seq else "before"


def after(record: CausalRecord, change: Entry, *, run: str | None = None) -> list[Entry]:
    return [e for e in invoked(record, run=run) if relative(e, change) == "after"]


# -- cancel -------------------------------------------------------------------------------


def dispatched_while_stop_waited(record: CausalRecord, run: str) -> list[Entry]:
    """Assertion 1: invocations after the stop arrived and before it committed (or with no
    commit, after it arrived)."""
    arrived = record.entries("stop.arrived", run=run)
    if not arrived:
        return []
    committed = record.entries("stop.committed", run=run)
    end = committed[0].seq if committed else None
    return [
        e
        for e in invoked(record, run=run)
        if e.seq > arrived[0].seq and (end is None or e.seq < end)
    ]


def dispatched_after_stop_committed(record: CausalRecord, run: str) -> list[Entry]:
    """Assertion 2: fresh invocations once the run is cancelled. Must be empty."""
    committed = record.entries("stop.committed", run=run)
    if not committed:
        return []
    return [e for e in invoked(record, run=run) if e.seq > committed[0].seq]


def admitted_after_stop_registered(record: CausalRecord, run: str) -> list[Entry]:
    """M39 D7: admissions after the cancel registered. Must be empty: the gate orders the two,
    and both entries are written inside it."""
    registered = record.entries("stop.registered", run=run)
    if not registered:
        return []
    return [e for e in record.entries("admitted", run=run) if e.seq > registered[0].seq]


def assert_no_dispatch_after_stop(record: CausalRecord, run: str) -> None:
    late = dispatched_after_stop_committed(record, run)
    assert late == [], f"dispatched after the cancel committed: {late}"
    admitted = admitted_after_stop_registered(record, run)
    assert admitted == [], f"admitted after the cancel registered: {admitted}"


# -- consequence class --------------------------------------------------------------------


@dataclass(frozen=True)
class Consequence:
    effect: Effect
    reversible: bool
    confirmed: Literal["read back", "unknown"]
    authority: str
    crossed: str  # e.g. "changed before 4, invoked at 6"


def confirmed(record: CausalRecord, effect: Entry) -> Literal["read back", "unknown"]:
    found = [
        e
        for e in record.entries("readback.observed", key=effect.data["key"])
        if e.seq > effect.seq and e.data["result"] == "agreement"
    ]
    return "read back" if found else "unknown"


SIDE_EFFECT: Mapping[str, Effect] = {
    "read": "read",
    "write": "internal write",
    "external": "external write",
}


@dataclass(frozen=True)
class ToolClass:
    effect: Effect
    reversible: bool  # an M26 undo exists for it


def effect_classes(
    manifests: Iterable[ToolManifest], undoable: Collection[tuple[str, str]]
) -> dict[str, ToolClass]:
    """Each tool's effect class, from its current manifests (D4: per effect, never per
    scenario). The engine's own settings and people tools are always included. The call
    doesn't carry the version, so a tool whose current versions disagree raises."""
    from gawe.api import people_runs, settings_runs

    found: dict[str, ToolClass] = {}
    for m in (*manifests, settings_runs.MANIFEST, people_runs.MANIFEST):
        if m.retired:
            continue
        c = ToolClass(SIDE_EFFECT[m.side_effect_class], (m.name, m.version) in undoable)
        if found.setdefault(m.name, c) != c:
            raise ValueError(f"{m.name}'s current versions disagree on their effect class")
    return found


def consequence(
    scenario: str,
    record: CausalRecord,
    effect: Entry,
    *,
    classes: Mapping[str, ToolClass],
    changed_at: str,
    invoked_at: str = "6",
) -> Consequence:
    """The class of one effect: its kind and reversibility from the tool it invoked, what
    changed from the scenario's catalogue row, whether it was confirmed from the record.
    Boundaries are section 3's numbers (3: approval decided, 4: step claimed, 6: target
    invoked)."""
    tool = effect.data["tool"]
    if tool not in classes:
        raise ValueError(f"no effect class for {tool!r}")
    c = classes[tool]
    return Consequence(
        effect=c.effect,
        reversible=c.reversible,
        confirmed=confirmed(record, effect),
        authority=row(scenario).authority,
        crossed=f"changed {changed_at}, invoked at {invoked_at}",
    )


# -- what a scenario pins -----------------------------------------------------------------


@dataclass(frozen=True)
class Observation:
    scenario: str
    outcome: str  # what happened, in the catalogue's words ("dispatches", "refused: …")
    invocations: Mapping[str, int]
    after_change: int  # invocations after the change the scenario is about
    run_status: str | None = None
    refusal: str | None = None
    consequences: Sequence[Consequence] = field(default_factory=tuple)

    @property
    def disposition(self) -> Disposition:
        return row(self.scenario).disposition


def observe(
    scenario: str,
    record: CausalRecord,
    *,
    run: str,
    outcome: str,
    change: Entry | None = None,
    run_status: str | None = None,
    refusal: str | None = None,
    consequences: Sequence[Consequence] = (),
) -> Observation:
    late = after(record, change, run=run) if change is not None else []
    return Observation(
        scenario=scenario,
        outcome=outcome,
        invocations=invocations(record, run=run),
        after_change=len(late),
        run_status=run_status,
        refusal=refusal,
        consequences=tuple(consequences),
    )


def counts_by_class(observations: Sequence[Observation]) -> dict[tuple[Any, ...], int]:
    """D4: "quantify consequences" means counts by class, not a rate."""
    counts: dict[tuple[Any, ...], int] = {}
    for o in observations:
        for c in o.consequences:
            key = (c.effect, c.reversible, c.confirmed, c.authority)
            counts[key] = counts.get(key, 0) + 1
    return counts
