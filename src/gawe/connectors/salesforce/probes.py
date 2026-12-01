"""Probes: does the org give the guarantees GAWE's rating writes rely on? (M31 S4, D7)

Each probe exercises one guarantee (M22) against a real org, through GAWE's own credential and
endpoint, on one contract (C-1004 by default, which no demo scene uses). It returns pass, fail
or not tested, with every check and its evidence. The connector declares a guarantee only if its
probe passed in the run recorded in `proved.json`.

- `idempotent_by_key`:
  - the same write twice with one key gives one operation, the same reply, and one revision
    move;
  - a write whose reply was lost, retried with its key, adds nothing.
- `authoritative_readback`: the operation read back by key holds exactly what was sent and the
  revision the write left, and the contract shows the rating; an unknown key reads back as
  nothing.
- `conditional_write`: a write bound to a revision another change moved is refused and leaves
  nothing, including when that change put the old rating back.
- `reversible`: a restore at the revision a write left puts the earlier rating back; one bound
  to a revision that moved since is refused.

A probe proves the org did this when it ran. It doesn't prove other code in the org (validation
rules, flows, other integrations) never interferes; a real deployment reruns them in its own org.
The contract's rating is put back as it was at the end.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from gawe.connectors.base import ConnectorError
from gawe.connectors.salesforce.client import SalesforceError, SalesforceUnavailable, soql_literal
from gawe.connectors.salesforce.connector import OPERATION_OBJECT, PROBED, SalesforceCLM
from gawe.connectors.salesforce.faults import FaultTransport

Result = Literal["pass", "fail", "not_tested"]
GUARANTEES = PROBED
CONTRACT = "C-1004"


@dataclass
class Probe:
    guarantee: str
    checks: list[tuple[str, bool]] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def check(self, name: str, ok: bool) -> None:
        self.checks.append((name, bool(ok)))

    @property
    def result(self) -> Result:
        if self.error is not None or not self.checks:
            return "fail"
        return "pass" if all(ok for _, ok in self.checks) else "fail"

    def record(self) -> dict[str, Any]:
        return {
            "guarantee": self.guarantee,
            "result": self.result,
            "checks": [{"check": name, "ok": ok} for name, ok in self.checks],
            "evidence": self.evidence,
            "error": self.error,
        }


def _key() -> str:
    return uuid.uuid4().hex + uuid.uuid4().hex


class Prober:
    def __init__(self, clm: SalesforceCLM, faults: FaultTransport, contract: str = CONTRACT):
        self.clm, self.faults, self.contract = clm, faults, contract

    # -- helpers -------------------------------------------------------------------------------

    def revision(self) -> int:
        return int(self.clm.contract_version(self.contract))

    def rating(self) -> dict[str, str] | None:
        return self.clm.current_assessment(self.contract)[0]

    def operations_for(self, key: str) -> int:
        rows = self.clm.client.query(
            f"SELECT Gawe_Key__c FROM {OPERATION_OBJECT} WHERE Gawe_Key__c = {soql_literal(key)}"
        )
        return len(rows)

    def write(self, level: str, key: str, version: int) -> dict[str, Any]:
        return self.clm.set_assessment(
            key, self.contract, level, f"probe {level}", contract_version=str(version)
        )

    def _run(self, guarantee: str, body: Callable[[Probe], None]) -> Probe:
        probe = Probe(guarantee)
        try:
            body(probe)
        except (ConnectorError, SalesforceError) as exc:
            probe.error = getattr(exc, "code", type(exc).__name__)
        return probe

    # -- the probes ----------------------------------------------------------------------------

    def idempotent_by_key(self) -> Probe:
        def body(p: Probe) -> None:
            key, start = _key(), self.revision()
            first = self.write("medium", key, start)
            again = self.write("medium", key, start)
            p.evidence |= {"revision_before": start, "revision_after": self.revision()}
            p.check("a repeat returns the first reply", again == first)
            p.check("one operation for the key", self.operations_for(key) == 1)
            p.check("the revision moved once", self.revision() == start + 1)

            lost, before = _key(), self.revision()
            self.faults.drop_reply_after_write = True
            try:
                self.write("high", lost, before)
                p.check("the reply was dropped", False)
            except SalesforceUnavailable:
                p.check("the reply was dropped", True)
            retried = self.write("high", lost, before)
            p.evidence |= {"lost_reply_revision_before": before, "after_retry": self.revision()}
            p.check("the retry found the applied write", retried["risk_level"] == "high")
            p.check("one operation after the lost reply", self.operations_for(lost) == 1)
            p.check("the lost reply's write moved the revision once", self.revision() == before + 1)

        return self._run("idempotent_by_key", body)

    def authoritative_readback(self) -> Probe:
        def body(p: Probe) -> None:
            key, start = _key(), self.revision()
            self.write("low", key, start)
            read = self.clm.operations.read(key, now=None)  # type: ignore[arg-type]
            p.evidence |= {"operation": read}
            sent = {
                "contract_id": self.contract,
                "risk_level": "low",
                "summary": "probe low",
                "record": {"contract_version": str(start)},
                "operation_key": key,
            }
            p.check("the operation is found by key", read is not None)
            p.check(
                "it holds exactly what was sent",
                read is not None and {k: read.get(k) for k in sent} == sent,
            )
            p.check(
                "it names the revision the write left",
                read is not None and read.get("result_version") == str(self.revision()),
            )
            p.check(
                "the contract shows the rating",
                self.rating() == {"risk_level": "low", "summary": "probe low"},
            )
            p.check(
                "an unknown key reads back as nothing",
                self.clm.operations.read(_key(), now=None) is None,  # type: ignore[arg-type]
            )

        return self._run("authoritative_readback", body)

    def conditional_write(self) -> Probe:
        def body(p: Probe) -> None:
            bound = self.revision()
            self.write("high", _key(), bound)  # another change moves the revision
            key = _key()
            try:
                self.write("low", key, bound)
                p.check("a write bound to a moved revision is refused", False)
            except ConnectorError as exc:
                p.check(
                    "a write bound to a moved revision is refused", exc.code == "record_changed"
                )
            p.check("nothing was logged under its key", self.operations_for(key) == 0)
            p.check(
                "the rating is the other change's",
                (self.rating() or {}).get("risk_level") == "high",
            )

            back, at_back = self.revision(), self.rating() or {"risk_level": "high"}
            self.write("medium", _key(), back)  # away...
            self.write(at_back["risk_level"], _key(), back + 1)  # ...and back to what it was
            p.check("the rating is what it was", self.rating() == at_back)
            again = _key()
            try:
                self.write("low", again, back)
                p.check("refused after a change and back", False)
            except ConnectorError as exc:
                p.check("refused after a change and back", exc.code == "record_changed")
            p.check("nothing was logged after a change and back", self.operations_for(again) == 0)
            p.evidence |= {"bound": bound, "changed_and_back_from": back, "now": self.revision()}

        return self._run("conditional_write", body)

    def reversible(self) -> Probe:
        def body(p: Probe) -> None:
            prior = self.rating()
            self.write("low", _key(), self.revision())
            left = self.revision()
            reply = self.clm.restore_assessment(
                _key(), self.contract, prior, contract_version=str(left)
            )
            p.check(
                "a restore at the revision the write left works",
                reply["contract_id"] == self.contract,
            )
            p.check("the earlier rating is back", self.rating() == prior)
            try:
                self.clm.restore_assessment(
                    _key(), self.contract, prior, contract_version=str(left)
                )
                p.check("a restore bound to a moved revision is refused", False)
            except ConnectorError as exc:
                p.check(
                    "a restore bound to a moved revision is refused", exc.code == "record_changed"
                )
            p.evidence |= {"write_left": left, "now": self.revision(), "prior": prior}

        return self._run("reversible", body)

    def run_all(self) -> list[Probe]:
        before = self.rating()
        try:
            return [
                self.idempotent_by_key(),
                self.authoritative_readback(),
                self.conditional_write(),
                self.reversible(),
            ]
        finally:
            if self.rating() != before:  # leave the contract as found
                self.clm.restore_assessment(
                    _key(), self.contract, before, contract_version=str(self.revision())
                )


# D1 option B, plain REST with no code in the org: informational, and not runnable with GAWE's
# own credential, which by design (D5) can't edit Contract or create operation records.
COMPARISON = {
    "guarantee": "plain_rest_conditional_write",
    "result": "not_tested",
    "reason": (
        "needs direct edit rights on Contract and create on the operation log; GAWE's "
        "credential has neither, by design (M31 D5), and granting them only for this comparison "
        "would test a credential GAWE doesn't use"
    ),
}
