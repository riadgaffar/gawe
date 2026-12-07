"""`python -m gawe.connectors.salesforce` (M31):

seed-apex [--check]   write connectors/salesforce/scripts/seed.apex and seed_files.apex (or
                      check they are current)
check                 a read-only readiness check with GAWE's own credential (GAWE_SF_* in .env):
                      a token, the org, C-1001, every deal value, and each sample contract's
                      named file (ids, type and size, never the content), and whether the
                      recorded proof applies to this org. Writes nothing. Exits nonzero if
                      anything GAWE needs is missing, a sample contract's file included.
cleanup-files --target-org ALIAS
                      the owner's command (M37 S6): through the owner's `sf` session, delete
                      every probe or live-test file on C-1003 and C-1004 and put C-1004's named
                      file back on its sample. Checks first that ALIAS is the org GAWE's
                      credential reaches, and changes nothing if it isn't.
"""

import argparse
import sys
from collections.abc import Sequence
from typing import TextIO

from gawe.connectors.base import ConnectorError
from gawe.connectors.salesforce.client import SalesforceClient, SalesforceError
from gawe.connectors.salesforce.config import SalesforceConfig, SalesforceConfigError
from gawe.connectors.salesforce.connector import (
    SalesforceCLM,
    document_bound_proved,
    load_proof,
    proof_applies,
)
from gawe.connectors.salesforce.probes import CONTRACT, OTHER_CONTRACT, cleanup_probe_files
from gawe.connectors.salesforce.seed import FILES_SCRIPT, SCRIPT, seed_apex, seed_files_apex
from gawe.connectors.salesforce.sf_cli import SfCliError, SfCliFiles, checked_files
from gawe.core.sources import SourceError

SAMPLE_CONTRACTS = ("C-1001", "C-1002", "C-1003", "C-1004")  # what seed_files.apex names


def check(out: TextIO) -> int:
    try:
        config = SalesforceConfig.from_env()
    except SalesforceConfigError as exc:
        print(f"not configured: {exc}", file=out)
        return 2
    clm = SalesforceCLM(SalesforceClient(config))
    try:
        kind = clm.check_org()
    except SalesforceConfigError as exc:
        print(f"refusing this org: {exc}", file=out)
        return 2
    try:
        record, revision = clm.current_contract("C-1001")
        values = clm.deal_values()
    except SalesforceError as exc:
        print(
            f"Salesforce refused: {exc.code} (status {exc.status}, request id {exc.request_id})",
            file=out,
        )
        return 1
    except ConnectorError as exc:
        print(f"the org isn't ready: {exc.code} (see docs/salesforce.md)", file=out)
        return 1
    print(f"connected to {config.instance_url} ({kind})", file=out)
    print(f"C-1001: deal value {record.get('deal_value')}, revision {revision}", file=out)
    # M37: which file GAWE would read for each sample contract; metadata only, nothing downloaded.
    refused = 0
    for contract_id in SAMPLE_CONTRACTS:
        try:
            chosen = clm.documents.choose(contract_id)
        except SourceError as exc:
            print(f"{contract_id}'s file: refused ({exc.code})", file=out)
            refused += 1
            continue
        print(
            f"{contract_id}'s file: {chosen.document_id} version {chosen.version_id}, "
            f"{chosen.label}, {chosen.size} bytes",
            file=out,
        )
    proof = load_proof()
    applies = proof_applies(proof, clm.org)
    print(
        "recorded proof: "
        + (
            f"applies to this org (document_bound: {document_bound_proved(proof, clm.org)})"
            if applies
            else "doesn't apply to this org; run the probes (M37 S6)"
        ),
        file=out,
    )
    if refused:
        print(f"not ready: {refused} sample contract(s) without a readable named file", file=out)
        return 1
    print(f"{len(values)} contracts with a deal value: {', '.join(sorted(values))}", file=out)
    return 0


def cleanup_files(target_org: str, out: TextIO) -> int:
    try:
        clm = SalesforceCLM(SalesforceClient(SalesforceConfig.from_env()))
        clm.check_org()
        files = checked_files(SfCliFiles(target_org), clm)
    except (SalesforceConfigError, SfCliError, SalesforceError, ConnectorError) as exc:
        print(f"refused, nothing changed: {exc}", file=out)
        return 2
    problems = cleanup_probe_files(files, (CONTRACT, OTHER_CONTRACT))
    for problem in problems:
        print(f"left: {problem}", file=out)
    print("cleaned up" if not problems else f"{len(problems)} step(s) failed", file=out)
    return 1 if problems else 0


def main(argv: Sequence[str] | None = None, out: TextIO = sys.stdout) -> int:
    parser = argparse.ArgumentParser(prog="python -m gawe.connectors.salesforce")
    commands = parser.add_subparsers(dest="command", required=True)
    seed = commands.add_parser("seed-apex", help="write the demo contracts' anonymous Apex")
    seed.add_argument("--check", action="store_true", help="fail if the file is out of date")
    commands.add_parser("check", help="read-only smoke check with GAWE's credential")
    cleanup = commands.add_parser(
        "cleanup-files", help="the owner's cleanup of probe and live-test files (M37 S6)"
    )
    cleanup.add_argument("--target-org", required=True, help="the owner's sf org alias")
    args = parser.parse_args(argv)
    if args.command == "check":
        return check(out)
    if args.command == "cleanup-files":
        return cleanup_files(args.target_org, out)
    stale = 0
    for script, text in ((SCRIPT, seed_apex()), (FILES_SCRIPT, seed_files_apex())):
        if args.check:
            current = script.read_text(encoding="utf-8") if script.exists() else ""
            ok = current == text
            print(f"{script.name} is {'current' if ok else 'out of date'}", file=out)
            stale += not ok
        else:
            script.write_text(text, encoding="utf-8")
            print(f"wrote {script}", file=out)
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
