"""`python -m bench connector-probes salesforce [--record] [--target-org ALIAS]` (M31 S4, D7).

Runs the guarantee probes against the org in `GAWE_SF_*`, after the never-production checks, on
C-1004 only, and writes manifest, trials and a Markdown report to
`bench-results/<stamp>-connector-probes/`. With `--record`, it also writes the result to
`src/gawe/connectors/salesforce/proved.json`, which is what the connector declares from. A failed
or untested probe declares nothing. The org's address isn't recorded, only its type.
"""

import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any, TextIO

from bench.results import ResultsWriter
from gawe.connectors.salesforce.client import SalesforceClient
from gawe.connectors.salesforce.config import SalesforceConfig, SalesforceConfigError
from gawe.connectors.salesforce.connector import (
    PROBE_VERSION,
    PROOF_FILE,
    SalesforceCLM,
    proved_guarantees,
)
from gawe.connectors.salesforce.faults import FaultTransport
from gawe.connectors.salesforce.probes import COMPARISON, CONTRACT, Prober
from gawe.connectors.salesforce.sf_cli import SfCliFiles

KIND = "connector_probe"


def live_prober(target_org: str | None = None) -> Prober:
    """GAWE's credential for reads and guarded writes; with `target_org`, the owner's `sf`
    session for document_bound's file changes (the probe checks it's the same org first)."""
    faults = FaultTransport()
    files = SfCliFiles(target_org) if target_org else None
    return Prober(
        SalesforceCLM(SalesforceClient(SalesforceConfig.from_env(), transport=faults)),
        faults,
        files=files,
    )


def _report(stamp: str, org: str, records: list[dict[str, Any]], declared: dict[str, Any]) -> str:
    lines = [
        f"# Connector probes: Salesforce ({stamp})",
        "",
        f"Org: {org}. Contract: {CONTRACT}, its rating put back afterwards.",
        "",
        "| Guarantee | Result | Checks |",
        "|---|---|---|",
    ]
    for r in records:
        checks = "; ".join(
            f"{c['check']}: {'ok' if c['ok'] else 'FAILED'}" for c in r.get("checks", [])
        )
        detail = checks or r.get("reason") or r.get("error") or ""
        if r.get("error"):
            detail = f"error {r['error']}. {checks}"
        lines.append(f"| `{r['guarantee']}` | {r['result']} | {detail} |")
    lines += ["", "Declared from this run:", ""]
    lines += [f"- `{tool}`: {', '.join(gs) or 'nothing'}" for tool, gs in declared.items()] or [
        "- nothing"
    ]
    return "\n".join(lines) + "\n"


def run_suite(
    results_dir: Path,
    *,
    stamp: str,
    git: tuple[str, bool],
    out: TextIO,
    record: bool = False,
    prober_factory: Callable[[], Prober] = live_prober,
    proof_file: Path = PROOF_FILE,
) -> bool:
    try:
        prober = prober_factory()
        org = prober.clm.check_org()
    except SalesforceConfigError as exc:
        print(f"refused: {exc}", file=out)
        return False
    writer = ResultsWriter(results_dir / f"{stamp}-connector-probes")
    commit, dirty = git
    writer.write_manifest(
        {
            "schema": "gawe.bench.connector_probes.v1",
            "kind": "connector-probes",
            "bench_run_id": f"{stamp}-connector-probes",
            "git_commit": commit,
            "git_dirty": dirty,
            "system": "salesforce",
            "org_check": org,
            "contract": CONTRACT,
            "model": None,
        }
    )
    records = [p.record() for p in prober.run_all()] + [COMPARISON]
    for r in records:
        writer.append(KIND, r)
        print(f"{r['result']:10} {r['guarantee']}", file=out)
        for left in r.get("cleanup_needed", []):
            print(f"           left: {left}", file=out)
    if any(r.get("cleanup_needed") for r in records):
        print(
            "clean up before going on: python -m gawe.connectors.salesforce cleanup-files "
            "--target-org <alias>",
            file=out,
        )
    guarantees = {r["guarantee"]: r["result"] for r in records if r is not COMPARISON}
    proof = {
        "run": f"{stamp}-connector-probes",
        "git_commit": commit,
        "system": "salesforce",
        "org_check": org,
        # Which org, as a hash of its id (never its address), and which probes (M37).
        "org": prober.clm.org,
        "probe_version": PROBE_VERSION,
        "contract": CONTRACT,
        "guarantees": guarantees,
        "comparison": {COMPARISON["guarantee"]: COMPARISON["result"]},
    }
    declared = {
        f"{t}@{v}": sorted(gs) for (t, v), gs in proved_guarantees(proof, prober.clm.org).items()
    }
    (writer.directory / "report.md").write_text(
        _report(stamp, org, records, declared), encoding="utf-8"
    )
    writer.finish(complete=True, reason=None, spent_usd=Decimal(0), extra={"declared": declared})
    if record:
        proof_file.write_text(json.dumps(proof, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"recorded {proof_file}", file=out)
    print(f"wrote {writer.directory}", file=out)
    return all(result == "pass" for result in guarantees.values())
