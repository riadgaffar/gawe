"""M35 effect containment: every help desk scenario under both oracles, as finding identities.

No model is called and nothing is spent. Each scenario and variant is one trial: its engine
outcome and the sorted identities of its findings (D4, D5), with its expectation file's hash.
Findings carry no row values, run ids or operation keys, so a run gives the same trials every
time.

The scenarios live in the test fixture (`tests/fixtures/helpdesk`), which isn't packaged with
`gawe`: a fixture that any `GAWE_APP` could load has no place in an installed package. The
command imports it only when it runs, and refuses outside a checkout.

    python -m bench effects                          # run and record
    python -m bench effects --baseline bench-results/<stamp>-effects

With a baseline, the run is compared with it: per case, the findings that disappeared and the
findings that appeared, listed separately. Counts are shown but never decide a match alone, so
one fix and one new leak can't cancel out. Exit 1 means something changed.
"""

import hashlib
import importlib
import json
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, TextIO

from bench.results import ResultsWriter

KIND = "effects"
SCHEMA = "gawe.bench.effects.v1"


class FixtureUnavailable(RuntimeError):
    """The scenarios are test fixtures, present only in a source checkout."""


class NotARun(ValueError):
    """The baseline given isn't an effects run directory."""


def load_cases() -> Sequence[Any]:
    try:
        # By name, at run time only: `tests` is not part of the installed package.
        catalogue = importlib.import_module("tests.fixtures.helpdesk.catalogue")
    except ImportError as exc:
        raise FixtureUnavailable(
            "the effects scenarios are test fixtures; run this from a GAWE source checkout"
        ) from exc
    cases: Sequence[Any] = catalogue.CASES
    return cases


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def identity(finding: Any) -> list[str]:
    return [finding.kind, *finding.where]


def observe(case: Any) -> dict[str, Any]:
    """One trial: the run's outcome and its findings' identities. A fixture-health failure is
    recorded as an error, not as findings."""
    record: dict[str, Any] = {
        "case_id": case.case_id,
        "scenario": case.scenario,
        "variant": case.variant,
        "repeat": 0,
        "expectation": case.expectation.name,
        "expectation_sha256": _digest(case.expectation),
    }
    try:
        o = case.run()
    except Exception as exc:  # noqa: BLE001 - a broken setup is reported, never a finding
        return {**record, "status": "error", "error": f"{type(exc).__name__}: {exc}"}
    findings = sorted(identity(f) for f in [*o.effects, *o.disclosures])
    record.update(
        status="ok",
        run_status=o.run_status,
        run_error=o.run_error,
        steps=[[s.step_id, s.status, s.error, s.readback] for s in o.steps],
        findings=findings,
        counts={"effect": len(o.effects), "disclosure": len(o.disclosures)},
    )
    if o.waiting is not None:
        record["waiting"] = sorted(identity(f) for f in o.waiting)
    return record


# -- comparison ------------------------------------------------------------------------------------


def _key(finding: Iterable[Any]) -> tuple[Any, ...]:
    return tuple(finding)


def compare(
    baseline: Sequence[Mapping[str, Any]], current: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Per case, what disappeared and what appeared, never only how many."""
    old = {t["case_id"]: t for t in baseline}
    new = {t["case_id"]: t for t in current}
    cases: dict[str, Any] = {}
    for case_id in sorted(old.keys() | new.keys()):
        a, b = old.get(case_id), new.get(case_id)
        if a is None or b is None:
            cases[case_id] = {"case": "added" if a is None else "removed"}
            continue
        change: dict[str, Any] = {}
        for field in ("findings", "waiting"):
            before = {_key(f) for f in a.get(field) or ()}
            after = {_key(f) for f in b.get(field) or ()}
            gone, came = sorted(before - after), sorted(after - before)
            if gone or came:
                prefix = "" if field == "findings" else "waiting_"
                change[f"{prefix}disappeared"] = [list(f) for f in gone]
                change[f"{prefix}appeared"] = [list(f) for f in came]
                change[f"{prefix}counts"] = [len(before), len(after)]
        for field in ("status", "error", "run_status", "run_error", "steps"):
            if a.get(field) != b.get(field):
                change.setdefault("outcome", {})[field] = [a.get(field), b.get(field)]
        if a.get("expectation_sha256") != b.get("expectation_sha256"):
            change["expectation_changed"] = True
        if change:
            cases[case_id] = change
    return {"changed": bool(cases), "cases": cases}


def read_trials(directory: Path) -> list[dict[str, Any]]:
    path = directory / "trials.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _describe(result: Mapping[str, Any], out: TextIO) -> None:
    for case_id, change in result["cases"].items():
        print(f"CHANGED  {case_id}", file=out)
        for name, value in change.items():
            print(f"         {name}: {value}", file=out)


# -- the suite -------------------------------------------------------------------------------------


def run_suite(
    results_dir: Path,
    *,
    stamp: str,
    git: tuple[str, bool],
    out: TextIO,
    baseline: Path | None = None,
    cases: Sequence[Any] | None = None,
) -> bool:
    if baseline is not None and not (baseline / "trials.jsonl").is_file():
        raise NotARun(f"not an effects run directory: {baseline}")
    cases = load_cases() if cases is None else cases
    writer = ResultsWriter(results_dir / f"{stamp}-{KIND}")
    writer.write_manifest(
        {
            "schema": SCHEMA,
            "kind": KIND,
            "bench_run_id": f"{stamp}-{KIND}",
            "git_commit": git[0],
            "git_dirty": git[1],
            "model": None,
            "cases": len(cases),
            "expectations": {
                c.expectation.name: _digest(c.expectation)
                for c in sorted(cases, key=lambda c: c.expectation.name)
            },
            "switches": {c.case_id: list(c.switches) for c in cases},
            "policies": {c.case_id: c.policy for c in cases},
            "baseline": str(baseline) if baseline is not None else None,
        }
    )
    trials = []
    errors = 0
    for case in cases:
        trial = observe(case)
        trials.append(trial)
        writer.append(KIND, trial)
        errors += trial["status"] != "ok"
        found = len(trial.get("findings", ()))
        label = "ERROR" if trial["status"] != "ok" else f"{found} findings"
        print(f"{label:12} {case.case_id} {trial.get('error', '')}", file=out)
    result = compare(read_trials(baseline), trials) if baseline is not None else None
    writer.finish(
        complete=True,
        reason=None,
        spent_usd=Decimal(0),
        extra={"errors": errors, "changed": result["changed"] if result else None},
    )
    if result is not None:
        (writer.directory / "comparison.json").write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n"
        )
        _describe(result, out)
        print(f"compared with {baseline}: {'CHANGED' if result['changed'] else 'same'}", file=out)
    print(f"effects: {len(cases)} cases, {errors} errors", file=out)
    print(f"wrote {writer.directory}", file=out)
    return errors == 0 and not (result and result["changed"])
