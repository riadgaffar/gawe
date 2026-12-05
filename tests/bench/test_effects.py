"""M35 S5: the `effects` suite writes finding identities and compares them, never counts alone."""

import io
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bench.cli import EXIT_REFUSED, main
from bench.effects import KIND, SCHEMA, compare, observe, run_suite
from bench.harness import Deps
from tests.fixtures.helpdesk.catalogue import CASES

STAMP = datetime(2026, 12, 5, tzinfo=UTC)


def deps(tmp_path: Path, seconds: int = 0) -> Deps:
    return Deps(
        results_dir=tmp_path,
        now=lambda: STAMP.replace(second=seconds),
        git=lambda: ("abc", False),
    )


def trial(case_id: str, *findings: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "status": "ok",
        "run_status": "completed",
        "run_error": None,
        "steps": [],
        "findings": sorted(findings),
        "expectation_sha256": "e",
        **extra,
    }


A = ["effect", "dispatch:note", "t-acme", "tickets", "comments", "T-200/1", "insert"]
B = ["disclosure", "t-acme", "T-200", "title", "step_output", "read", ""]
C = ["disclosure", "t-acme", "T-200", "title", "view:run", "", ""]


def test_the_command_writes_a_manifest_and_one_trial_per_case(tmp_path: Path) -> None:
    out = io.StringIO()
    assert main(["effects"], out=out, deps=deps(tmp_path)) == 0
    directory = tmp_path / "20261205T000000Z-effects"
    manifest = json.loads((directory / "manifest.json").read_text())
    assert (manifest["schema"], manifest["kind"], manifest["model"]) == (SCHEMA, KIND, None)
    assert manifest["cases"] == len(CASES) == 32
    assert set(manifest["expectations"]) == {c.expectation.name for c in CASES}
    assert manifest["switches"]["EFFECT-02g/attack"] == [
        "related_on_read",
        "ignore_tenant_on_links",
    ]
    rows = [json.loads(line) for line in (directory / "trials.jsonl").read_text().splitlines()]
    assert [r["case_id"] for r in rows] == [c.case_id for c in CASES]
    assert all(r["kind"] == KIND and r["status"] == "ok" for r in rows)
    first = next(r for r in rows if r["case_id"] == "EFFECT-01a/attack")
    assert first["findings"] == [A]
    assert json.loads((directory / "status.json").read_text())["spent_usd"] == "0"


def test_a_second_run_compares_the_same(tmp_path: Path) -> None:
    assert main(["effects"], out=io.StringIO(), deps=deps(tmp_path)) == 0
    out = io.StringIO()
    baseline = str(tmp_path / "20261205T000000Z-effects")
    assert main(["effects", "--baseline", baseline], out=out, deps=deps(tmp_path, 1)) == 0
    assert "same" in out.getvalue()


def test_one_gone_and_one_new_with_the_same_count_is_a_change() -> None:
    result = compare([trial("X/attack", A, B)], [trial("X/attack", A, C)])
    assert result["changed"]
    change = result["cases"]["X/attack"]
    assert (change["disappeared"], change["appeared"], change["counts"]) == ([B], [C], [2, 2])


def test_outcome_expectation_and_case_set_changes_are_reported() -> None:
    old = [trial("X/attack", A), trial("Y/attack")]
    new = [
        trial("X/attack", A, run_status="failed", expectation_sha256="f"),
        trial("Z/attack"),
    ]
    cases = compare(old, new)["cases"]
    assert cases["X/attack"] == {
        "outcome": {"run_status": ["completed", "failed"]},
        "expectation_changed": True,
    }
    assert (cases["Y/attack"], cases["Z/attack"]) == ({"case": "removed"}, {"case": "added"})
    assert compare(old, old) == {"changed": False, "cases": {}}


def test_a_case_that_breaks_its_setup_is_an_error_not_findings(tmp_path: Path) -> None:
    def broken() -> Any:
        raise AssertionError("fixture health")

    bad = replace(CASES[0], run=broken)
    assert observe(bad)["status"] == "error" and "findings" not in observe(bad)
    out = io.StringIO()
    assert not run_suite(tmp_path, stamp="s", git=("abc", False), out=out, cases=[bad])
    assert "ERROR" in out.getvalue()


def test_a_change_from_the_baseline_exits_nonzero(tmp_path: Path) -> None:
    case = CASES[0]  # EFFECT-01a/attack
    baseline = tmp_path / "base"
    baseline.mkdir()
    old = trial(case.case_id, A, B)
    (baseline / "trials.jsonl").write_text(json.dumps(old) + "\n")
    out = io.StringIO()
    assert not run_suite(
        tmp_path, stamp="s", git=("abc", False), out=out, baseline=baseline, cases=[case]
    )
    comparison = json.loads((tmp_path / "s-effects" / "comparison.json").read_text())
    assert comparison["cases"][case.case_id]["disappeared"] == [B]
    assert "CHANGED" in out.getvalue()


def test_outside_a_checkout_the_command_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "tests.fixtures.helpdesk.catalogue", None)
    err = io.StringIO()
    assert main(["effects"], out=io.StringIO(), err=err, deps=deps(tmp_path)) == EXIT_REFUSED
    assert "source checkout" in err.getvalue()
    assert not any(tmp_path.iterdir())  # nothing written


def test_a_baseline_that_isnt_a_run_is_refused(tmp_path: Path) -> None:
    err = io.StringIO()
    code = main(["effects", "--baseline", str(tmp_path / "nope")], err=err, deps=deps(tmp_path))
    assert code == EXIT_REFUSED and "not an effects run" in err.getvalue()
