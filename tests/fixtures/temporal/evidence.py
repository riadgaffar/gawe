"""Evidence kept when a scenario fails (plan, "When a scenario disagrees with its prediction").

A scenario's schema is dropped at its end, so whatever a failure needs for diagnosis is written
out first: the causal record, every barrier's state (which were reached, released, aborted, or
timed out against their deadline), the runner's state, and every row in the scenario's schema.
Timing-dependent scenarios may not fail the same way twice, so this is the record of the run
that did.

The test's outcome comes from the reports `tests/contract/conftest.py` stashes on each item.
Evidence goes under `bench-results/m38-evidence/` (ignored by git), or `GAWE_M38_EVIDENCE`.
"""

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from tests.fixtures.temporal.app import Scenario

ROOT = Path(__file__).parents[3]
REPORTS = pytest.StashKey[dict[str, pytest.TestReport]]()


def failed(request: pytest.FixtureRequest) -> pytest.TestReport | None:
    """The failing report for this test's setup or call, if either failed."""
    reports: dict[str, pytest.TestReport] = request.node.stash.get(REPORTS, {})
    for phase in ("setup", "call"):
        report = reports.get(phase)
        if report is not None and report.failed:
            return report
    return None


def directory() -> Path:
    configured = os.environ.get("GAWE_M38_EVIDENCE")
    return Path(configured) if configured else ROOT / "bench-results" / "m38-evidence"


def keep_on_failure(request: pytest.FixtureRequest, scenario: "Scenario") -> Path | None:
    """Write the scenario's evidence if its test failed; returns where, or None."""
    report = failed(request)
    if report is None:
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", request.node.name)[:120]
    where = directory() / f"{stamp}-{name}"
    write(where, scenario, failure=f"{request.node.nodeid}\n\n{report.longreprtext}")
    return where


def write(where: Path, scenario: "Scenario", *, failure: str = "") -> None:
    where.mkdir(parents=True, exist_ok=True)
    (where / "failure.txt").write_text(failure)
    with (where / "record.jsonl").open("w") as out:
        for e in scenario.record.entries():
            out.write(json.dumps({"seq": e.seq, "kind": e.kind, **e.data}, default=str) + "\n")
    _json(where / "barriers.json", scenario.barriers.snapshot())
    app = scenario.current
    if app is not None:
        runner = app.runner
        _json(
            where / "runner.json",
            {
                "held": runner.held,
                "queued": runner.queued,
                "dropped": runner.dropped,
                "crashed": runner.crashed,
                "alive": runner.alive,
                "errors": [repr(e) for e in runner.errors],
            },
        )
    tables = where / "tables"
    tables.mkdir(exist_ok=True)
    for table, rows in rows_by_table(scenario.engine).items():
        _json(tables / f"{table}.json", rows)


def rows_by_table(engine: Any) -> dict[str, list[dict[str, Any]]]:
    """Every non-empty table in the scenario's own schema (it holds only this scenario)."""
    from sqlalchemy import text

    found: dict[str, list[dict[str, Any]]] = {}
    with engine.connect() as conn:
        names = conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE' "
                "ORDER BY table_name"
            )
        ).scalars()
        for table in list(names):
            rows = conn.execute(text(f'SELECT * FROM "{table}"')).mappings().all()
            if rows:
                found[table] = [dict(r) for r in rows]
    return found


def _json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, default=str) + "\n")
