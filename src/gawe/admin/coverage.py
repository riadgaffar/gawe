"""M37 coverage: API document attempts and independently confirmed ratings, over an inventory.

The period filters attempt totals, not the latest facts: an old refusal must not disappear from
unresolved just because the report uses a recent --since. Ratings may originate outside the API;
only attempts (and therefore the refusal rate and never-tried classification) are API-only.

Each contract gets one status from its latest attempt and latest confirmed rating:
- never tried (API): no API source attempt;
- unresolved: the latest attempt was refused, with no confirmed rating since;
- accepted, no confirmed rating since: the document was read, but no rating was confirmed after
  it (the run is waiting, was rejected, failed, or its write wasn't confirmed);
- rated: a confirmed rating at or after the latest attempt.

The inventory is the deployment's contract system, which isn't divided by tenant. So with more
than one tenant the report needs `--tenant`: otherwise every tenant would show every contract,
most of them as never tried.
"""

import os
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TextIO

from sqlalchemy import Engine, text

from gawe.admin.commands import AdminError, resolve_tenant
from gawe.api.wiring import Stores, postgres_stores
from gawe.apps.contract_review import ASSESSMENT, PROFILE_NAME, RATING_HISTORY, contract_system
from gawe.connectors.base import Ledger
from gawe.connectors.contracts import ContractSystem
from gawe.core.document_attempts import DocumentAttempt
from gawe.core.statemachine import StepStatus
from gawe.core.verification import READBACK_KIND


@dataclass(frozen=True)
class Rating:
    at: datetime
    level: str
    run_id: str
    step_id: str


@dataclass(frozen=True)
class ContractCoverage:
    contract_id: str
    attempt: DocumentAttempt | None
    rating: Rating | None
    unresolved: bool
    never_tried: bool
    accepted_unrated: bool = False

    @property
    def status(self) -> str:
        if self.never_tried:
            return "never tried (API)"
        if self.unresolved:
            return "unresolved"
        if self.accepted_unrated:
            return "accepted, no confirmed rating since"
        return "rated"


@dataclass(frozen=True)
class Coverage:
    contracts: tuple[ContractCoverage, ...]
    accepted: int
    refused: dict[str, int]

    @property
    def total(self) -> int:
        return self.accepted + sum(self.refused.values())

    @property
    def refusal_rate(self) -> float | None:
        return sum(self.refused.values()) / self.total if self.total else None


def latest_rating(stores: Stores, tenant: str, contract_id: str) -> Rating | None:
    if stores.history is None:
        raise ValueError("coverage needs a history reader")
    found: list[Rating] = []
    for entry in stores.history.earlier(tenant, ASSESSMENT, RATING_HISTORY, contract_id):
        if entry.status is not StepStatus.SUCCEEDED:
            continue
        for job in stores.maintenance.for_run(tenant, entry.run_id):
            if (
                job.kind != READBACK_KIND
                or job.step_id != entry.step_id
                or job.action_hash != entry.action_hash
                or job.payload.get("tool") != ASSESSMENT
                or job.payload.get("version") != entry.tool_version
                or (job.result or {}).get("outcome") != "agreement"
            ):
                continue
            # Read-back agreement, not the run start or the tool's reply, timestamps a rating.
            at = job.evidence.get("observed_at")
            level = entry.resolved_args.get("risk_level")
            if not isinstance(at, str) or level not in {"low", "medium", "high"}:
                continue
            confirmed = datetime.fromisoformat(at)
            if confirmed.tzinfo is None:
                continue
            executions = stores.executions.attempts(entry.run_id, entry.step_id)
            if not any(
                e.status == "succeeded" and e.idempotency_key == job.operation_key
                for e in executions
            ):
                continue
            found.append(Rating(confirmed, level, entry.run_id, entry.step_id))
    return max(found, key=lambda r: (r.at, r.run_id, r.step_id), default=None)


def report(
    clm: ContractSystem, stores: Stores, tenant: str, *, since: datetime | None = None
) -> Coverage:
    inventory = sorted(set(clm.contract_ids()))
    attempts = [
        a
        for a in stores.attempts.for_tenant(tenant)
        if a.profile == PROFILE_NAME and a.source_id in inventory
    ]
    latest = {a.source_id: a for a in attempts}
    contracts = []
    for cid in inventory:
        attempt, rating = latest.get(cid), latest_rating(stores, tenant, cid)
        unrated_since = attempt is not None and (rating is None or rating.at <= attempt.created_at)
        unresolved = unrated_since and attempt is not None and attempt.outcome == "refused"
        accepted_unrated = unrated_since and attempt is not None and attempt.outcome == "accepted"
        contracts.append(
            ContractCoverage(cid, attempt, rating, unresolved, attempt is None, accepted_unrated)
        )
    period = [a for a in attempts if since is None or a.created_at >= since]
    return Coverage(
        tuple(contracts),
        sum(a.outcome == "accepted" for a in period),
        dict(sorted(Counter(a.code for a in period if a.code is not None).items())),
    )


def render(coverage: Coverage, tenant: str, out: TextIO, *, since: datetime | None = None) -> None:
    print(f"Tenant {tenant}: eligible contracts visible to GAWE only.", file=out)
    print(
        "Attempts and refusal rate: API source starts only; CLI, benches and uploads excluded.",
        file=out,
    )
    print("Latest facts: all time. Ratings: confirmed writes from any start path.", file=out)
    print("Contract | latest attempt | latest confirmed rating | status", file=out)
    for row in coverage.contracts:
        a, r = row.attempt, row.rating
        attempt = (
            "none"
            if a is None
            else f"{a.created_at.isoformat()} {a.outcome} {a.code or ''}".rstrip()
        )
        rating = "none" if r is None else f"{r.at.isoformat()} {r.level}"
        print(f"{row.contract_id} | {attempt} | {rating} | {row.status}", file=out)
    rate = "n/a" if coverage.refusal_rate is None else f"{coverage.refusal_rate:.1%}"
    print(
        f"Period: {since.isoformat() if since else 'all time'}; attempts={coverage.total}; "
        f"accepted={coverage.accepted}; refused={sum(coverage.refused.values())}; "
        f"refusal rate={rate}",
        file=out,
    )
    for code, count in coverage.refused.items():
        print(f"  {code}: {count}", file=out)
    rows = coverage.contracts
    print(
        f"Unresolved={sum(r.unresolved for r in rows)}; "
        f"accepted, no confirmed rating since={sum(r.accepted_unrated for r in rows)}; "
        f"never tried (API)={sum(r.never_tried for r in rows)}",
        file=out,
    )


def command(engine: Engine, tenant: str | None, since: datetime | None, out: TextIO) -> None:
    # No bundle/engine assembly: the report must not seed app settings or execute work.
    with engine.connect() as conn:
        tenants = (
            [resolve_tenant(conn, tenant)]
            if tenant
            else list(
                conn.execute(text("SELECT CAST(id AS text) FROM tenants ORDER BY id")).scalars()
            )
        )
    if len(tenants) > 1:
        raise AdminError(
            "several tenants share this deployment's contract inventory; name one with --tenant"
        )
    # The configured contract system: the mock, or Salesforce (`GAWE_CLM`, checked as at startup).
    clm = contract_system(
        Ledger(Path(os.environ.get("GAWE_DEMO_DIR", ".demo-data")) / "ledger.jsonl")
    )
    stores = postgres_stores(engine)
    for tid in tenants:
        render(report(clm, stores, tid, since=since), tid, out, since=since)
