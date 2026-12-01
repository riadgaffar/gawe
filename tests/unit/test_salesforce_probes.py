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
from gawe.connectors.salesforce import SalesforceClient, SalesforceCLM
from gawe.connectors.salesforce.connector import (
    PROBED,
    TOOL_GUARANTEES,
    load_proof,
    proved_guarantees,
)
from gawe.connectors.salesforce.fake import FakeSalesforce, fake_config
from gawe.connectors.salesforce.faults import FaultTransport
from gawe.connectors.salesforce.probes import CONTRACT, Prober
from gawe.llm.fake import FakeProvider

ALL_PASS = {
    "run": "x",
    "system": "salesforce",
    "org_check": "Developer Edition",
    "guarantees": dict.fromkeys(PROBED, "pass"),
}


def prober(fake: FakeSalesforce | None = None) -> tuple[FakeSalesforce, Prober]:
    fake = fake or FakeSalesforce(SEED)
    faults = FaultTransport(fake.transport())
    return fake, Prober(SalesforceCLM(SalesforceClient(fake_config(), transport=faults)), faults)


def results(p: Prober) -> dict[str, str]:
    return {probe.guarantee: probe.result for probe in p.run_all()}


# --- the probes ---------------------------------------------------------------------------------


def test_every_probe_passes_on_an_org_that_behaves_as_designed() -> None:
    fake, p = prober()
    before = p.rating()
    assert results(p) == dict.fromkeys(PROBED, "pass")
    assert p.rating() == before  # the contract's rating is put back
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


def test_a_probe_that_errors_fails_and_says_why() -> None:
    fake, p = prober()
    fake.contracts.pop(CONTRACT)
    probe = p.authoritative_readback()
    assert probe.result == "fail" and probe.error == "contract_not_found"


# --- what the connector declares ----------------------------------------------------------------


def test_nothing_is_declared_without_a_proof_from_a_checked_org() -> None:
    assert proved_guarantees(None) == {}
    assert proved_guarantees({**ALL_PASS, "org_check": None}) == {}


def test_each_tool_declares_only_what_it_relies_on_and_passed() -> None:
    declared = proved_guarantees(ALL_PASS)
    assert declared[cr.ASSESSMENT_4] == frozenset(PROBED)
    assert declared[("crm.restore_assessment", "2.0.0")] == frozenset(PROBED[:3])
    partial = {**ALL_PASS, "guarantees": {**ALL_PASS["guarantees"], "conditional_write": "fail"}}
    assert "conditional_write" not in proved_guarantees(partial)[cr.ASSESSMENT_4]
    assert set(TOOL_GUARANTEES) == cr.CONTRACT_WRITES


def test_the_recorded_proof_backs_every_declared_guarantee() -> None:
    proof = load_proof()
    if proof is None:
        pytest.skip("no probe run recorded yet")
    assert proof["system"] == "salesforce" and proof["org_check"]
    assert set(proof["guarantees"]) == set(PROBED)
    assert set(proof["guarantees"].values()) <= {"pass", "fail", "not_tested"}
    passed = {g for g, r in proof["guarantees"].items() if r == "pass"}
    for tool, guarantees in proved_guarantees(proof).items():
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
    assert [t["guarantee"] for t in trials] == [*PROBED, "plain_rest_conditional_write"]
    assert trials[-1]["result"] == "not_tested"
    manifest = json.loads((directory / "manifest.json").read_text())
    assert manifest["org_check"] == "Developer Edition" and manifest["model"] is None
    report = (directory / "report.md").read_text()
    assert "| `conditional_write` | pass |" in report and "crm.write_assessment@4.0.0" in report
    proof = json.loads(proof_file.read_text())
    assert proof["guarantees"] == dict.fromkeys(PROBED, "pass")
    assert proved_guarantees(proof)[cr.ASSESSMENT_4] == frozenset(PROBED)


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
