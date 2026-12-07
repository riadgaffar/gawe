"""M31 S5, M37 S6: contract review on a real Salesforce org, end to end (`make test-live`).

Each run starts from a contract id and reads that contract's own seeded file from Salesforce
(M37): the reference on the run must be the named file's current version, with the sample's
hash. So these need the files seeded and the `document_bound` proof recorded first (S6).

The engine as it runs: contract review with `SalesforceCLM.from_proof` (what the probes proved),
the scripted demo model, policy, approvals, read-back and undo. Only the contract system is real.
It writes ratings to C-1001 and C-1002 through GAWE's endpoint and puts both back afterwards.
A person editing a contract in Salesforce's UI is tried by hand (docs/m31-plan.md, S5); here
"someone else changed it" is a write through the endpoint, which moves the revision the same way.
"""

import hashlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.wiring import assemble, memory_stores
from gawe.apps import contract_review as cr
from gawe.connectors.salesforce import SalesforceClient, SalesforceCLM, SalesforceConfig
from gawe.demo.model import DemoModel
from gawe.demo.scenes import BY_ID, SAMPLES
from tests.helpers import signer

pytestmark = pytest.mark.skipif(
    os.environ.get("GAWE_LIVE") != "1" or not SalesforceConfig.configured(),
    reason="live Salesforce tests: run `make test-live` with GAWE_SF_* in .env",
)
ALICE = Identity("t1", "alice", frozenset({"case_manager"}))
BOB = Identity("t1", "bob", frozenset({"legal_reviewer"}))
CONTRACTS = ("C-1001", "C-1002")


@pytest.fixture(scope="module")
def clm() -> Iterator[SalesforceCLM]:
    connector = SalesforceCLM.from_proof(SalesforceClient(SalesforceConfig.from_env()))
    connector.check_org()
    before = {c: connector.current_assessment(c)[0] for c in CONTRACTS}
    yield connector
    for contract, rating in before.items():  # leave the demo contracts as found
        now, revision = connector.current_assessment(contract)
        if now != rating:
            connector.restore_assessment(
                os.urandom(32).hex(), contract, rating, contract_version=revision
            )


@pytest.fixture
def svc(clm: SalesforceCLM) -> Any:
    return assemble(
        cr.bundle(Path(tempfile.mkdtemp()), clm=clm),
        stores=memory_stores(),
        signer=signer(),
        provider=DemoModel(),
        background=InlineBackground(),
    )


def start(svc: Any, scene_id: str) -> Any:
    """A scene's run, started from its contract id; the file is read from Salesforce."""
    scene = BY_ID[scene_id]
    contract_id = scene.document.split("_", 1)[0]
    run = svc.start_run(
        ALICE, objective=scene.objective, profile="contract_review", source_id=contract_id
    )
    view = svc.get_run(ALICE, run.run_id)
    read = view.source_version
    assert read is not None and read.system == "salesforce"
    assert read.sha256 == hashlib.sha256((SAMPLES / scene.document).read_bytes()).hexdigest()
    return view


def approve(svc: Any, run_id: str) -> Any:
    (item,) = [i for i in svc.inbox(BOB) if i.run_id == run_id]
    svc.decide(BOB, item.approval_id, decision="approved", action_hash=item.action_hash)
    return svc.get_run(ALICE, run_id)


def test_each_sample_contract_names_the_file_gawe_reads(clm: SalesforceCLM) -> None:
    for contract_id in ("C-1001", "C-1002", "C-1003", "C-1004"):
        chosen = clm.documents.choose(contract_id)  # ids only; raises if unnamed or unreadable
        assert chosen.document_id and chosen.version_id


def test_the_proof_makes_the_rating_automatic_and_the_signature_by_hand(clm: SalesforceCLM) -> None:
    b = cr.bundle(Path(tempfile.mkdtemp()), clm=clm)
    assert b.prepare_only == {cr.SIGNATURE: "legal_reviewer"}
    assert cr.ASSESSMENT_4 in b.undoable


def test_a_low_rating_waits_for_legal_then_is_written_to_salesforce_and_undone(
    clm: SalesforceCLM, svc: Any
) -> None:
    before = clm.current_assessment("C-1001")[0]
    paused = start(svc, "c1001-review")
    assert paused.status == "paused_for_approval"
    assess = next(s for s in paused.steps if s.step_id == "assess")
    assert "low-risk-needs-legal" in assess.policy_rule_ids

    done = approve(svc, paused.run_id)
    assert done.status == "completed"
    (evidence,) = [
        e for e in svc.verification_evidence(ALICE, done.run_id) if e.step_id == "assess"
    ]
    assert evidence.outcome == "agreement"  # read back from Salesforce's own log
    rating, _ = clm.current_assessment("C-1001")
    assert rating is not None and rating["risk_level"] == "low"  # visible in Salesforce

    undone = svc.request_undo(ALICE, done.run_id, "assess")
    if undone.status == "paused_for_approval":  # an undo goes through policy too (M26)
        undone = approve(svc, undone.run_id)
    assert undone.status == "completed"
    assert clm.current_assessment("C-1001")[0] == before


def test_a_contract_changed_after_approval_is_refused_and_shows_what_changed(
    clm: SalesforceCLM, svc: Any
) -> None:
    paused = start(svc, "c1001-review")
    (item,) = [i for i in svc.inbox(BOB) if i.run_id == paused.run_id]
    # Someone else changes the contract while the approval waits.
    _, revision = clm.current_assessment("C-1001")
    clm.set_assessment(
        os.urandom(32).hex(), "C-1001", "high", "changed elsewhere", contract_version=revision
    )
    svc.decide(BOB, item.approval_id, decision="approved", action_hash=item.action_hash)
    view = svc.get_run(ALICE, paused.run_id)
    assess = next(s for s in view.steps if s.step_id == "assess")
    assert assess.status != "succeeded" and "record_changed" in (assess.error or "")
    assert clm.current_assessment("C-1001")[0] == {
        "risk_level": "high",
        "summary": "changed elsewhere",
    }


def test_a_large_deals_signature_is_only_prepared(clm: SalesforceCLM, svc: Any) -> None:
    run = start(svc, "c1002-signature")
    view = svc.get_run(ALICE, run.run_id)
    while view.status == "paused_for_approval":  # whatever waits for a person, approve it
        pending = [i for who in (BOB,) for i in svc.inbox(who) if i.run_id == run.run_id]
        if not pending:
            break
        view = approve(svc, run.run_id)
    sign = next(s for s in view.steps if s.step_id == "sign")
    assert view.status == "waiting_for_person" and sign.status == "prepared"
    assert sign.policy_outcome == "needs_approval" and sign.approver_role == "finance_approver"
