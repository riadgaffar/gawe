"""M31 S4: the guarantee probes, what the connector declares from them, and M22 at startup.

The probes run here against the fake, once as designed and once with the endpoint broken in each
way a probe is meant to catch. The real run is `python -m bench connector-probes salesforce`.
"""

import io
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.helpers import signer
from tests.unit.test_salesforce_connector import SEED

from bench.cli import main
from bench.connector_probes import run_suite
from bench.harness import Deps
from gawe.api.background import InlineBackground
from gawe.api.wiring import assemble, memory_stores
from gawe.apps import contract_review as cr
from gawe.connectors.base import ConnectorError
from gawe.connectors.salesforce import SalesforceClient, SalesforceCLM
from gawe.connectors.salesforce.connector import (
    DOCUMENT_PROBE,
    PROBE_VERSION,
    PROBED,
    TOOL_GUARANTEES,
    document_bound_proved,
    load_proof,
    org_identity,
    proved_guarantees,
)
from gawe.connectors.salesforce.fake import FakeSalesforce, fake_config
from gawe.connectors.salesforce.faults import FaultTransport
from gawe.connectors.salesforce.probes import (
    CONTRACT,
    GUARANTEES,
    OTHER_CONTRACT,
    Prober,
    cleanup_probe_files,
)
from gawe.llm.fake import FakeProvider

ORG = org_identity(FakeSalesforce({}).organization_id)
ALL_PASS = {
    "run": "x",
    "system": "salesforce",
    "org_check": "Developer Edition",
    "org": ORG,
    "probe_version": PROBE_VERSION,
    "guarantees": dict.fromkeys(GUARANTEES, "pass"),
}


def prober(
    fake: FakeSalesforce | None = None, *, files: bool = True
) -> tuple[FakeSalesforce, Prober]:
    """The fake's own hooks make the admin's file changes (live: the owner's session)."""
    fake = fake or FakeSalesforce(SEED)
    faults = FaultTransport(fake.transport())
    clm = SalesforceCLM(SalesforceClient(fake_config(), transport=faults))
    return fake, Prober(clm, faults, files=fake if files else None)


def results(p: Prober) -> dict[str, str]:
    return {probe.guarantee: probe.result for probe in p.run_all()}


# --- the probes ---------------------------------------------------------------------------------


def test_every_probe_passes_on_an_org_that_behaves_as_designed() -> None:
    fake, p = prober()
    before = p.rating()
    files_before = (set(fake.files), set(fake.links), fake.named(CONTRACT))
    assert results(p) == dict.fromkeys(GUARANTEES, "pass")
    assert p.rating() == before  # the contract's rating is put back
    assert (set(fake.files), set(fake.links), fake.named(CONTRACT)) == files_before
    assert {json.loads(o["Gawe_Record__c"])["contract_id"] for o in fake.operations.values()} == {
        CONTRACT
    }


class Broken(FakeSalesforce):
    """The fake endpoint with one guarantee broken."""

    def __init__(self, broken: str) -> None:
        super().__init__(SEED)
        self.broken = broken

    def _rating(self, body: Any) -> httpx.Response:
        if self.broken == "conditional_write":
            body = {
                **body,
                "contract_version": str(self.contracts[body["contract_id"]]["Gawe_Revision__c"]),
            }
        if self.broken == "idempotent_by_key":
            self.operations.pop(str(body["key"]), None)  # forgets earlier writes under the key
        if self.broken == "authoritative_readback":
            response = super()._rating(body)
            record = (
                json.loads(self.operations[str(body["key"])]["Gawe_Record__c"])
                if str(body["key"]) in self.operations
                else None
            )
            if record is not None:
                record["summary"] = "something else"  # the log disagrees with what was written
                self.operations[str(body["key"])]["Gawe_Record__c"] = json.dumps(record)
            return response
        return super()._rating(body)


@pytest.mark.parametrize(
    "broken", ["conditional_write", "idempotent_by_key", "authoritative_readback"]
)
def test_each_broken_guarantee_fails_its_probe(broken: str) -> None:
    _, p = prober(Broken(broken))
    found = results(p)
    assert found[broken] == "fail"


def test_document_bound_passes_only_when_every_file_change_moves_the_revision() -> None:
    fake, p = prober()
    probe = p.document_bound()
    assert probe.result == "pass", probe.checks
    names = {name.split(":")[0] for name, _ in probe.checks}
    assert {
        "a new version",
        "an existing file linked",
        "the named file moved",
        "a link removed",
        "the named file is another contract's",
        "the name cleared",
        "the named file deleted",
    } <= names
    fake.file_triggers = set()  # an org without the M37 triggers
    probe = p.document_bound()
    assert probe.result == "fail"
    failed = {name for name, ok in probe.checks if not ok}
    assert "a new version: the revision moved" in failed
    assert "a new version: a write prepared before it is refused" in failed
    assert "the named file moved: the revision moved" not in failed  # a Contract edit: it moves


@pytest.mark.parametrize(
    ("missing", "case"),
    [
        ("new_version", "a new version"),
        ("link_insert", "an existing file linked"),
        ("link_delete", "a link removed"),
        ("document_delete", "the named file deleted"),
    ],
)
def test_the_probe_catches_each_trigger_path_missing_on_its_own(missing: str, case: str) -> None:
    fake, p = prober()
    fake.file_triggers.discard(missing)
    probe = p.document_bound()
    assert probe.result == "fail"
    failed = {name.split(":")[0] for name, ok in probe.checks if not ok}
    assert case in failed
    assert failed <= {case, "the files were left as found"}, failed


def files_state(fake: FakeSalesforce) -> tuple[set[str], set[tuple[str, str]], str | None]:
    return set(fake.files), set(fake.links), fake.named(CONTRACT)


def seeded(fake: FakeSalesforce) -> str:
    """C-1004 as seeded: its sample named, and S0's test file also linked."""
    sample = fake.attach(CONTRACT, b"C-1004 sample", "TEXT", "GAWE sample C-1004")
    fake.attach(CONTRACT, b"the S0 file", "TEXT", "S0 test file")
    fake.attach(OTHER_CONTRACT, b"C-1003's file", "TEXT", "GAWE sample C-1003")
    fake.name(CONTRACT, sample)
    return sample


def failing(times: int, call: Any) -> Any:
    """`call`, failing its first `times` uses as a lost admin session would."""
    left = [times]

    def wrapped(*args: Any) -> Any:
        if left[0] > 0:
            left[0] -= 1
            raise ConnectorError("admin_session_lost")
        return call(*args)

    return wrapped


def test_document_bound_leaves_the_files_as_found_when_it_errors_partway() -> None:
    fake, p = prober()
    seeded(fake)
    before = files_state(fake)
    fake.unlink = failing(1, fake.unlink)  # type: ignore[method-assign]
    probe = p.document_bound()
    assert probe.result == "fail" and probe.error == "admin_session_lost"
    assert probe.cleanup_needed == [] and files_state(fake) == before


def test_a_failed_delete_is_retried_in_cleanup_and_the_file_isnt_lost() -> None:
    fake, p = prober()
    seeded(fake)
    before = files_state(fake)
    fake.delete = failing(1, fake.delete)  # type: ignore[method-assign]  # the named file's
    probe = p.document_bound()
    assert probe.result == "fail" and probe.error == "admin_session_lost"
    assert probe.cleanup_needed == [] and files_state(fake) == before


def test_what_cleanup_couldnt_do_is_reported_and_the_cleanup_command_finishes_it() -> None:
    fake, p = prober()
    sample = seeded(fake)
    before = files_state(fake)
    real_delete, real_name = fake.delete, fake.name
    fake.delete = failing(99, real_delete)  # type: ignore[method-assign]
    fake.name = failing(0, real_name)  # type: ignore[method-assign]
    probe = p.document_bound()
    assert probe.result == "fail"
    assert probe.cleanup_needed and all("deleting failed" in c for c in probe.cleanup_needed)
    assert ("the files were left as found", False) in probe.checks
    assert "cleanup_needed" in probe.record()
    fake.delete = real_delete  # type: ignore[method-assign]
    assert cleanup_probe_files(fake, (CONTRACT, OTHER_CONTRACT)) == []
    assert files_state(fake) == before and fake.named(CONTRACT) == sample


def test_a_failed_field_restore_doesnt_stop_the_deletes() -> None:
    fake, p = prober()
    sample = seeded(fake)
    real_name = fake.name
    calls = [0]

    def name_failing_in_cleanup(contract_id: str, document_id: str | None) -> None:
        calls[0] += 1
        if document_id == sample:  # restoring the original
            raise ConnectorError("admin_session_lost")
        real_name(contract_id, document_id)

    fake.name = name_failing_in_cleanup  # type: ignore[method-assign]
    probe = p.document_bound()
    assert any("restoring its named file failed" in c for c in probe.cleanup_needed)
    assert all(not t.startswith("GAWE probe") for t in fake.linked_titles(CONTRACT).values())
    fake.name = real_name  # type: ignore[method-assign]
    assert fake.named(CONTRACT) != sample  # the field still names a deleted probe file
    assert cleanup_probe_files(fake, (CONTRACT,)) == []
    assert fake.named(CONTRACT) == sample


def test_the_cleanup_command_names_the_sample_again_when_a_probe_file_is_named() -> None:
    fake, _ = prober()
    sample = seeded(fake)
    probe_file = fake.attach(CONTRACT, b"x", "TEXT", "GAWE probe: left over")
    fake.name(CONTRACT, probe_file)
    assert cleanup_probe_files(fake, (CONTRACT, OTHER_CONTRACT)) == []
    assert fake.named(CONTRACT) == sample and probe_file not in fake.files


def test_file_changes_to_another_org_are_refused_before_anything_changes() -> None:
    fake, p = prober()
    seeded(fake)
    before = files_state(fake)

    class OtherOrg:
        def __getattr__(self, name: str) -> Any:
            if name == "org_id":
                return lambda: "00D000000000009AAA"
            return getattr(fake, name)

    p.files = OtherOrg()  # type: ignore[assignment]
    probe = p.document_bound()
    assert probe.error == "file_changes_target_mismatch" and probe.checks == []
    assert files_state(fake) == before


def test_without_an_admin_session_document_bound_is_not_tested() -> None:
    _, p = prober(files=False)
    probe = p.document_bound()
    assert probe.result == "not_tested" and "admin" in probe.record()["reason"]
    assert probe.checks == []


def test_a_probe_that_errors_fails_and_says_why() -> None:
    fake, p = prober()
    fake.contracts.pop(CONTRACT)
    probe = p.authoritative_readback()
    assert probe.result == "fail" and probe.error == "contract_not_found"


# --- what the connector declares ----------------------------------------------------------------


def test_nothing_is_declared_without_a_proof_from_a_checked_org() -> None:
    assert proved_guarantees(None, ORG) == {}
    assert proved_guarantees({**ALL_PASS, "org_check": None}, ORG) == {}
    assert document_bound_proved(ALL_PASS, ORG)
    assert not document_bound_proved(None, ORG)
    assert not document_bound_proved({**ALL_PASS, "org_check": None}, ORG)
    for result in ("fail", "not_tested"):
        guarantees = {**ALL_PASS["guarantees"], DOCUMENT_PROBE: result}
        assert not document_bound_proved({**ALL_PASS, "guarantees": guarantees}, ORG)
    without = {**ALL_PASS, "guarantees": dict.fromkeys(PROBED, "pass")}
    assert not document_bound_proved(without, ORG)


def test_a_proof_counts_only_in_the_org_and_probe_version_it_was_recorded_with() -> None:
    other = org_identity("00D000000000002AAA")
    assert proved_guarantees(ALL_PASS, other) == {} and not document_bound_proved(ALL_PASS, other)
    assert proved_guarantees(ALL_PASS, None) == {}  # an org that didn't say which it is
    old = {k: v for k, v in ALL_PASS.items() if k not in {"org", "probe_version"}}
    assert proved_guarantees(old, ORG) == {}  # recorded before M37: no org, earlier probes
    earlier = {**ALL_PASS, "probe_version": "gawe.salesforce.probes.v1"}
    assert proved_guarantees(earlier, ORG) == {} and not document_bound_proved(earlier, ORG)
    assert org_identity("00D000000000001AAA") == org_identity("00D000000000001")  # 15 or 18


def test_a_proof_from_org_a_is_refused_in_org_b(tmp_path: Path) -> None:
    fake_b = FakeSalesforce(SEED)
    fake_b.organization_id = "00D000000000002AAA"  # another Developer Edition org
    clm = SalesforceCLM.from_proof(
        SalesforceClient(fake_config(), transport=fake_b.transport()), ALL_PASS
    )
    assert clm.org != ORG and clm.GUARANTEES == {} and not clm.document_bound
    with pytest.raises(ValueError, match="document_bound"):
        cr.bundle(tmp_path, clm=clm)


def test_an_org_that_doesnt_say_which_it_is_is_refused() -> None:
    from gawe.connectors.salesforce import SalesforceConfigError

    fake = FakeSalesforce(SEED)
    fake.organization_id = None  # type: ignore[assignment]  # the endpoint from before M37
    with pytest.raises(SalesforceConfigError, match="which org"):
        SalesforceCLM.from_proof(
            SalesforceClient(fake_config(), transport=fake.transport()), ALL_PASS
        )


def test_each_tool_declares_only_what_it_relies_on_and_passed() -> None:
    declared = proved_guarantees(ALL_PASS, ORG)
    assert declared[cr.ASSESSMENT_4] == frozenset(PROBED)
    assert declared[("crm.restore_assessment", "2.0.0")] == frozenset(PROBED[:3])
    partial = {**ALL_PASS, "guarantees": {**ALL_PASS["guarantees"], "conditional_write": "fail"}}
    assert "conditional_write" not in proved_guarantees(partial, ORG)[cr.ASSESSMENT_4]
    assert set(TOOL_GUARANTEES) == cr.CONTRACT_WRITES


def test_the_recorded_proof_backs_every_declared_guarantee() -> None:
    proof = load_proof()
    if proof is None:
        pytest.skip("no probe run recorded yet")
    assert proof["system"] == "salesforce" and proof["org_check"]
    # Recorded before M37, the proof has no document_bound yet; Salesforce mode refuses to start
    # until S6 records one (M37 D8).
    assert set(PROBED) <= set(proof["guarantees"]) <= set(GUARANTEES)
    assert set(proof["guarantees"].values()) <= {"pass", "fail", "not_tested"}
    passed = {g for g, r in proof["guarantees"].items() if r == "pass"}
    for tool, guarantees in proved_guarantees(proof, proof.get("org")).items():
        assert guarantees <= passed, tool
    assert "salesforce.com" not in json.dumps(proof)  # the org's address isn't recorded


# --- contract review, once proved, and M22 ------------------------------------------------------


def test_once_proved_the_rating_writes_run_and_undo_is_available(tmp_path: Path) -> None:
    fake = FakeSalesforce(SEED)
    clm = SalesforceCLM.from_proof(
        SalesforceClient(fake_config(), transport=fake.transport()), ALL_PASS
    )
    b = cr.bundle(tmp_path, clm=clm)
    assert b.prepare_only == {cr.SIGNATURE: "legal_reviewer"}  # signatures stay by hand (D3)
    assert set(b.undoable) == set(cr.UNDOABLE)


@pytest.mark.parametrize("missing", sorted(PROBED[:3]))
def test_m22_refuses_to_start_if_a_write_could_run_without_a_guarantee(
    tmp_path: Path, missing: str
) -> None:
    fake = FakeSalesforce(SEED)
    guarantees = {**ALL_PASS["guarantees"], missing: "fail"}
    clm = SalesforceCLM.from_proof(
        SalesforceClient(fake_config(), transport=fake.transport()),
        {**ALL_PASS, "guarantees": guarantees},
    )
    b = cr.bundle(tmp_path, clm=clm)
    assert cr.ASSESSMENT_4 in b.prepare_only  # contract review makes it prepare-only...
    forced = replace(b, prepare_only={cr.SIGNATURE: "legal_reviewer"}, undoable={})
    with pytest.raises(ValueError, match="relies on"):  # ...and M22 refuses if anything didn't
        assemble(
            forced,
            stores=memory_stores(),
            signer=signer(),
            provider=FakeProvider([]),
            background=InlineBackground(),
        )


def test_without_reversible_there_is_no_undo(tmp_path: Path) -> None:
    fake = FakeSalesforce(SEED)
    proof = {**ALL_PASS, "guarantees": {**ALL_PASS["guarantees"], "reversible": "not_tested"}}
    clm = SalesforceCLM.from_proof(
        SalesforceClient(fake_config(), transport=fake.transport()), proof
    )
    b = cr.bundle(tmp_path, clm=clm)
    assert b.undoable == {} and b.prepare_only == {cr.SIGNATURE: "legal_reviewer"}


# --- the command --------------------------------------------------------------------------------


def test_the_command_writes_the_run_and_records_the_proof(tmp_path: Path) -> None:
    out = io.StringIO()
    proof_file = tmp_path / "proved.json"
    ok = run_suite(
        tmp_path,
        stamp="20261201T000000Z",
        git=("abc123", False),
        out=out,
        record=True,
        prober_factory=lambda: prober()[1],
        proof_file=proof_file,
    )
    assert ok
    directory = tmp_path / "20261201T000000Z-connector-probes"
    trials = [json.loads(line) for line in (directory / "trials.jsonl").read_text().splitlines()]
    assert [t["guarantee"] for t in trials] == [*GUARANTEES, "plain_rest_conditional_write"]
    assert trials[-1]["result"] == "not_tested"
    manifest = json.loads((directory / "manifest.json").read_text())
    assert manifest["org_check"] == "Developer Edition" and manifest["model"] is None
    report = (directory / "report.md").read_text()
    assert "| `conditional_write` | pass |" in report and "crm.write_assessment@4.0.0" in report
    proof = json.loads(proof_file.read_text())
    assert proof["guarantees"] == dict.fromkeys(GUARANTEES, "pass")
    assert proved_guarantees(proof, ORG)[cr.ASSESSMENT_4] == frozenset(PROBED)
    assert document_bound_proved(proof, ORG)
    assert proof["org"] == ORG and proof["probe_version"] == PROBE_VERSION
    assert "00D" not in json.dumps(proof)  # the hash, never the org's id


def test_a_production_org_is_refused_and_nothing_is_written(tmp_path: Path) -> None:
    fake = FakeSalesforce(SEED)
    fake.organization_type, fake.is_sandbox = "Enterprise Edition", False
    out = io.StringIO()
    ok = run_suite(
        tmp_path,
        stamp="s",
        git=("abc", False),
        out=out,
        record=True,
        prober_factory=lambda: prober(fake)[1],
        proof_file=tmp_path / "proved.json",
    )
    assert not ok and "refused" in out.getvalue()
    assert list(tmp_path.iterdir()) == [] and fake.operations == {}


def test_the_cli_refuses_without_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("GAWE_SF_INSTANCE_URL", "GAWE_SF_CLIENT_ID", "GAWE_SF_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    out = io.StringIO()
    deps = Deps(
        results_dir=tmp_path,
        now=lambda: datetime(2026, 12, 1, tzinfo=UTC),
        git=lambda: ("abc", False),
    )
    assert main(["connector-probes", "salesforce"], out=out, deps=deps) != 0
    assert "refused: set GAWE_SF_INSTANCE_URL" in out.getvalue()
    assert list(tmp_path.iterdir()) == []
