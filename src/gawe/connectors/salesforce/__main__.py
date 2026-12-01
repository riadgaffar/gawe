"""`python -m gawe.connectors.salesforce` (M31):

seed-apex [--check]   write connectors/salesforce/scripts/seed.apex (or check it is current)
check                 a read-only smoke check with GAWE's own credential (GAWE_SF_* in .env):
                      a token, then C-1001 and every deal value. Writes nothing.
"""

import argparse
import sys
from collections.abc import Sequence
from typing import TextIO

from gawe.connectors.base import ConnectorError
from gawe.connectors.salesforce.client import SalesforceClient, SalesforceError
from gawe.connectors.salesforce.config import SalesforceConfig, SalesforceConfigError
from gawe.connectors.salesforce.connector import SalesforceCLM
from gawe.connectors.salesforce.seed import SCRIPT, seed_apex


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
    print(f"{len(values)} contracts with a deal value: {', '.join(sorted(values))}", file=out)
    return 0


def main(argv: Sequence[str] | None = None, out: TextIO = sys.stdout) -> int:
    parser = argparse.ArgumentParser(prog="python -m gawe.connectors.salesforce")
    commands = parser.add_subparsers(dest="command", required=True)
    seed = commands.add_parser("seed-apex", help="write the demo contracts' anonymous Apex")
    seed.add_argument("--check", action="store_true", help="fail if the file is out of date")
    commands.add_parser("check", help="read-only smoke check with GAWE's credential")
    args = parser.parse_args(argv)
    if args.command == "check":
        return check(out)
    text = seed_apex()
    if args.check:
        current = SCRIPT.read_text(encoding="utf-8") if SCRIPT.exists() else ""
        print("seed.apex is current" if current == text else "seed.apex is out of date", file=out)
        return 0 if current == text else 1
    SCRIPT.write_text(text, encoding="utf-8")
    print(f"wrote {SCRIPT}", file=out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
