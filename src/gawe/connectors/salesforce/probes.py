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
- `document_bound` (M37 D8): each change to the contract's files moves its revision, so a write
  prepared before it is refused: a new version of the named file, a file linked, the named file
  moved to that file, that link removed, the named file pointed at another contract's file, and
  the named file deleted. These changes need an admin's rights, which GAWE's credential doesn't
  have (by design), so they go through `FileChanges`: the owner's session live, the fake's hooks
  offline. With no `FileChanges` the probe isn't tested, and nothing about documents is declared.

A probe proves the org did this when it ran. It doesn't prove other code in the org (validation
rules, flows, other integrations) never interferes; a real deployment reruns them in its own org.
The contract's rating is put back as it was at the end.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from gawe.connectors.base import ConnectorError
from gawe.connectors.salesforce.client import SalesforceError, SalesforceUnavailable, soql_literal
from gawe.connectors.salesforce.connector import (
    DOCUMENT_PROBE,
    OPERATION_OBJECT,
    PROBED,
    SalesforceCLM,
    org_identity,
)
from gawe.connectors.salesforce.faults import FaultTransport
from gawe.connectors.salesforce.sf_cli import SfCliError
from gawe.core.sources import SourceError

Result = Literal["pass", "fail", "not_tested"]
GUARANTEES = (*PROBED, DOCUMENT_PROBE)
CONTRACT = "C-1004"
OTHER_CONTRACT = "C-1003"  # holds a file the probe points C-1004's field at


PROBE_TITLE = "GAWE probe"  # every file the probe creates has a title starting with this
LIVE_TITLE = "GAWE live test"  # and every file the live file tests attach (S6)
SAMPLE_TITLE = "GAWE sample {contract_id}"  # the seeded file (seed_files.apex)


class FileChanges(Protocol):
    """An admin's changes to contract files, which GAWE's own credential can't make. Live, the
    owner's own session (M37 S6); offline, the fake's hooks."""

    def org_id(self) -> str:
        """Which org the changes go to. The probe refuses to change anything unless it's the
        org GAWE's credential reads."""
        ...

    def attach(self, contract_id: str, data: bytes, file_type: str, title: str) -> str:
        """A new file linked to the contract; returns its ContentDocument id."""
        ...

    def new_version(self, document_id: str, data: bytes) -> object: ...

    def link(self, contract_id: str, document_id: str) -> None: ...

    def unlink(self, contract_id: str, document_id: str) -> None: ...

    def linked_titles(self, contract_id: str) -> dict[str, str]:
        """The files linked to the contract, by id, with their titles."""
        ...

    def named(self, contract_id: str) -> str | None:
        """The contract's `Gawe_Document_Id__c`."""
        ...

    def name(self, contract_id: str, document_id: str | None) -> None: ...

    def delete(self, document_id: str) -> None: ...


def _why(exc: Exception) -> str:
    """The error's type and what it said: what the owner needs to fix a failed cleanup step.
    Messages here come from GAWE's own code or the `sf` CLI, never a token."""
    said = " ".join(str(exc).split())[:300]
    return f"{type(exc).__name__}: {said}" if said else type(exc).__name__


def cleanup_probe_files(
    files: FileChanges,
    contracts: tuple[str, ...],
    titles: tuple[str, ...] = (PROBE_TITLE, LIVE_TITLE),
) -> list[str]:
    """The standalone cleanup, for a probe run or live test that couldn't finish its own:
    deletes every file linked to these contracts whose title starts with one of `titles`, and
    where a contract's field names one (or a file no longer linked to it, such as a probe file
    already deleted), names the seeded sample again (or nothing, without exactly one). Each
    step is tried on its
    own; returns what it couldn't do. A probe file linked to no contract isn't found here."""
    problems: list[str] = []
    for contract_id in contracts:
        try:
            linked = files.linked_titles(contract_id)
        except Exception as exc:  # noqa: BLE001 - report it and go on with the next contract
            problems.append(f"{contract_id}: listing its files failed ({_why(exc)})")
            continue
        probe = [d for d, t in linked.items() if t.startswith(titles)]
        try:
            named = files.named(contract_id)
            if named in probe or (named is not None and named not in linked):
                sample = [
                    d
                    for d, t in linked.items()
                    if t == SAMPLE_TITLE.format(contract_id=contract_id)
                ]
                files.name(contract_id, sample[0] if len(sample) == 1 else None)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{contract_id}: restoring its named file failed ({_why(exc)})")
        for document_id in probe:
            try:
                files.delete(document_id)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{document_id}: deleting failed ({_why(exc)})")
    return problems


@dataclass
class Probe:
    guarantee: str
    checks: list[tuple[str, bool]] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    not_tested: str | None = None  # why it couldn't run; nothing is declared from it
    cleanup_needed: list[str] = field(default_factory=list)  # left for the cleanup command

    def check(self, name: str, ok: bool) -> None:
        self.checks.append((name, bool(ok)))

    @property
    def result(self) -> Result:
        if self.not_tested is not None and self.error is None and not self.checks:
            return "not_tested"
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
            **({"reason": self.not_tested} if self.not_tested else {}),
            **({"cleanup_needed": self.cleanup_needed} if self.cleanup_needed else {}),
        }


def _key() -> str:
    return uuid.uuid4().hex + uuid.uuid4().hex


class Prober:
    def __init__(
        self,
        clm: SalesforceCLM,
        faults: FaultTransport,
        contract: str = CONTRACT,
        *,
        files: FileChanges | None = None,
        other_contract: str = OTHER_CONTRACT,
    ) -> None:
        self.clm, self.faults, self.contract = clm, faults, contract
        self.files, self.other_contract = files, other_contract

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

    def document_bound(self) -> Probe:
        files = self.files
        if files is None:
            probe = Probe(DOCUMENT_PROBE)
            probe.not_tested = (
                "changing a contract's files needs an admin's rights, which GAWE's credential "
                "doesn't have; run it with the owner's session (M37 S6)"
            )
            return probe
        probe = Probe(DOCUMENT_PROBE)
        contract, other = self.contract, self.other_contract
        created: list[str] = []  # every file the probe made, until its delete succeeds
        original: list[str | None] = []

        def attach(contract_id: str, purpose: str) -> str:
            document_id = files.attach(
                contract_id, f"GAWE probe: {purpose}.".encode(), "TEXT", f"{PROBE_TITLE} {purpose}"
            )
            created.append(document_id)
            return document_id

        def delete(document_id: str) -> None:
            files.delete(document_id)
            created.remove(document_id)

        def case(p: Probe, name: str, change: Callable[[], object]) -> None:
            bound = self.revision()
            change()
            moved = self.revision()
            key = _key()
            try:
                self.write("low", key, bound)
                refused = False
            except ConnectorError as exc:
                refused = exc.code == "record_changed"
            p.evidence[name] = {"bound": bound, "after": moved}
            p.check(f"{name}: the revision moved", moved > bound)
            p.check(f"{name}: a write prepared before it is refused", refused)
            p.check(f"{name}: nothing was logged under its key", self.operations_for(key) == 0)

        def refusal() -> str | None:
            try:
                self.clm.documents.choose(contract)
            except SourceError as exc:
                return exc.code
            return None

        def body(p: Probe) -> None:
            if self.clm.org is None:
                self.clm.check_org()
            if org_identity(files.org_id()) != self.clm.org:  # before any change
                raise ConnectorError("file_changes_target_mismatch")
            original.append(files.named(contract))
            named = attach(contract, "the contract's file")
            files.name(contract, named)
            p.check("the probe's file is chosen", refusal() is None)
            case(p, "a new version", lambda: files.new_version(named, b"GAWE probe: v2."))
            # Each case changes one thing: these files exist before the case that uses them.
            spare = attach(other, "another file")
            elsewhere = attach(other, "another contract's file")
            case(p, "an existing file linked", lambda: files.link(contract, spare))
            case(p, "the named file moved", lambda: files.name(contract, spare))
            case(p, "a link removed", lambda: files.unlink(contract, spare))
            p.check("an unlinked named file is refused", refusal() == "document_not_linked")
            files.name(contract, named)
            case(
                p,
                "the named file is another contract's",
                lambda: files.name(contract, elsewhere),
            )
            p.check("another contract's file is refused", refusal() == "document_not_linked")
            case(p, "the name cleared", lambda: files.name(contract, None))
            p.check("an unnamed contract is refused", refusal() == "document_not_named")
            files.name(contract, named)
            case(p, "the named file deleted", lambda: delete(named))

        try:
            body(probe)
        except (ConnectorError, SalesforceError) as exc:
            probe.error = getattr(exc, "code", type(exc).__name__)
        except SfCliError as exc:  # the owner's session failed a change: say which
            probe.error = f"sf_cli: {exc}"
        finally:
            probe.cleanup_needed = self._leave_as_found(files, original, created)
        if probe.cleanup_needed:
            probe.check("the files were left as found", False)
        return probe

    def _leave_as_found(
        self, files: FileChanges, original: list[str | None], created: list[str]
    ) -> list[str]:
        """Puts the field back and deletes the probe's files, each step on its own; returns
        what's left for `cleanup_probe_files`."""
        problems: list[str] = []
        if original:
            try:
                if files.named(self.contract) != original[0]:
                    files.name(self.contract, original[0])
            except Exception as exc:  # noqa: BLE001 - try the rest, then report
                problems.append(f"{self.contract}: restoring its named file failed ({_why(exc)})")
        for document_id in list(created):
            try:
                files.delete(document_id)
                created.remove(document_id)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{document_id}: deleting failed ({_why(exc)})")
        # A file created whose id never came back (a reply GAWE couldn't read) isn't in
        # `created`; find it by its title, as the standalone cleanup would.
        problems += cleanup_probe_files(files, (self.contract, self.other_contract), (PROBE_TITLE,))
        return problems

    def run_all(self) -> list[Probe]:
        before = self.rating()
        try:
            return [
                self.idempotent_by_key(),
                self.authoritative_readback(),
                self.conditional_write(),
                self.reversible(),
                self.document_bound(),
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
