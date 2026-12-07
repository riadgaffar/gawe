"""M31 S1: the Salesforce connector, offline against an in-process fake of the org.

These prove GAWE's side of the protocol: the host check, the token, reads retried and writes not,
the connector's interface, a dropped reply settled by reading back, a moved revision refused,
and contract review's wiring. Only the live tests and probes (S3, S4) prove the org behaves so.
"""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.fixtures.documents import contract_text
from tests.helpers import signer

from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.wiring import assemble, memory_stores
from gawe.apps import contract_review as cr
from gawe.connectors.base import ConnectorError
from gawe.connectors.salesforce import (
    SalesforceClient,
    SalesforceCLM,
    SalesforceConfig,
    SalesforceConfigError,
    SalesforceError,
    check_host,
)
from gawe.connectors.salesforce.client import SalesforceUnavailable
from gawe.connectors.salesforce.fake import CLIENT_SECRET, FakeSalesforce, fake_config
from gawe.core.guarantees import EVERY_WRITE
from gawe.llm.fake import FakeProvider

SEED = {
    c["contract_id"]: c
    for c in json.loads((cr.HERE / "samples" / "clm_seed.json").read_text())["contracts"]
}
NEEDED = EVERY_WRITE | {"conditional_write"}
ALICE = Identity("t1", "alice", frozenset({"case_manager"}))
BOB = Identity("t1", "bob", frozenset({"legal_reviewer"}))


def org() -> tuple[FakeSalesforce, SalesforceCLM]:
    fake = FakeSalesforce(SEED)
    client = SalesforceClient(fake_config(), transport=fake.transport(), sleep=lambda _s: None)
    return fake, SalesforceCLM(client)


# --- never production, the host half (D6) -------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://gawe-dev-ed.develop.my.salesforce.com",
        "https://acme--uat.sandbox.my.salesforce.com/",
        "HTTPS://Gawe-Dev-Ed.Develop.My.Salesforce.com",
    ],
)
def test_developer_edition_and_sandbox_hosts_are_accepted(url: str) -> None:
    assert check_host(url).startswith("https://") and check_host(url).islower()


@pytest.mark.parametrize(
    "url",
    [
        "https://login.salesforce.com",
        "https://na1.salesforce.com",
        "https://acme.my.salesforce.com",  # a production My Domain
        "http://gawe-dev-ed.develop.my.salesforce.com",
        "https://gawe-dev-ed.develop.my.salesforce.com.evil.example",
        "https://gawe-dev-ed.develop.my.salesforce.com/services",
        "https://user:pw@gawe-dev-ed.develop.my.salesforce.com",
        "https://gawe-dev-ed.develop.my.salesforce.com:8443",
        "https://gawe-dev-ed.develop.my.salesforce.com?x=1",
    ],
)
def test_anything_else_is_refused(url: str) -> None:
    with pytest.raises(SalesforceConfigError):
        check_host(url)


def test_settings_come_from_the_environment_and_the_secret_is_never_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("GAWE_SF_INSTANCE_URL", "GAWE_SF_CLIENT_ID", "GAWE_SF_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SalesforceConfigError, match="GAWE_SF_INSTANCE_URL, GAWE_SF_CLIENT_ID"):
        SalesforceConfig.from_env()
    assert not SalesforceConfig.configured()
    monkeypatch.setenv("GAWE_SF_INSTANCE_URL", "https://gawe-dev-ed.develop.my.salesforce.com")
    monkeypatch.setenv("GAWE_SF_CLIENT_ID", "id")
    monkeypatch.setenv("GAWE_SF_CLIENT_SECRET", "s3cret-value")
    config = SalesforceConfig.from_env()
    assert config.client_secret == "s3cret-value" and "s3cret" not in repr(config)


# --- the client ---------------------------------------------------------------------------------


def test_one_token_is_reused_and_replaced_once_when_it_expires() -> None:
    fake, clm = org()
    clm.get_contract("C-1001")
    clm.get_contract("C-1002")
    assert fake.token_requests == 1
    fake.expire_tokens = True
    assert clm.get_contract("C-1003")["deal_value"] == 80000
    assert fake.token_requests == 2


def test_a_refused_token_is_an_error_without_the_secret() -> None:
    fake = FakeSalesforce(SEED)
    bad = SalesforceConfig(fake_config().instance_url, "fake-client-id", "wrong-secret")
    client = SalesforceClient(bad, transport=fake.transport())
    with pytest.raises(SalesforceError) as refused:
        client.query("SELECT Id FROM Contract WHERE Gawe_Contract_Id__c != null")
    assert refused.value.code == "token_refused" and refused.value.status == 400
    assert "wrong-secret" not in repr(refused.value) and CLIENT_SECRET not in str(refused.value)


def test_reads_are_retried_on_a_server_error_but_not_on_a_bad_request() -> None:
    fake, clm = org()
    clm.get_contract("C-1001")  # token first
    fake.fail_next_with = 503
    assert clm.get_contract("C-1001")["contract_id"] == "C-1001"
    fake.fail_next_with = 400
    with pytest.raises(SalesforceError) as refused:
        clm.get_contract("C-1001")
    assert refused.value.status == 400 and not isinstance(refused.value, SalesforceUnavailable)


def test_a_write_is_never_retried() -> None:
    fake, clm = org()
    revision = clm.contract_version("C-1001")
    fake.fail_next_with = 503
    with pytest.raises(SalesforceUnavailable):
        clm.set_assessment("k" * 64, "C-1001", "low", "s", contract_version=revision)
    assert fake.requests.count(("POST", "/services/apexrest/gawe/v1/rating")) == 1
    assert fake.operations == {}


def test_the_client_never_logs_the_secret(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    _, clm = org()
    clm.deal_values()
    assert CLIENT_SECRET not in caplog.text


# --- the connector ------------------------------------------------------------------------------


def test_contracts_read_like_the_mocks() -> None:
    fake, clm = org()
    contract = clm.get_contract("C-1002")
    assert contract == {k: v for k, v in SEED["C-1002"].items()}
    record, revision = clm.current_contract("C-1002")
    assert record == contract and revision == "1"
    assert clm.current_assessment("C-1002") == (None, "1")
    assert clm.deal_values() == {cid: float(c["deal_value"]) for cid, c in SEED.items()}
    with pytest.raises(ConnectorError, match="contract_not_found"):
        clm.get_contract("C-9999")


def test_a_rating_is_written_once_per_key_and_read_back() -> None:
    fake, clm = org()
    key = "a" * 64
    reply = clm.set_assessment(key, "C-1001", "low", "fine", contract_version="1")
    assert reply == {
        "assessment_id": f"as-{key[:12]}",
        "contract_id": "C-1001",
        "risk_level": "low",
    }
    again = clm.set_assessment(key, "C-1001", "low", "fine", contract_version="1")
    assert again == reply and len(fake.operations) == 1
    assert clm.current_assessment("C-1001") == ({"risk_level": "low", "summary": "fine"}, "2")
    read = clm.operations.read(key, now=None)  # type: ignore[arg-type]
    assert read is not None and read["operation_key"] == key
    assert (read["record"], read["result_version"]) == ({"contract_version": "1"}, "2")
    assert clm.operations.read("b" * 64, now=None) is None  # type: ignore[arg-type]


def test_a_moved_revision_is_refused_and_nothing_is_written() -> None:
    fake, clm = org()
    fake.edit("C-1001", deal_value=46000)
    fake.edit("C-1001", deal_value=45000)  # and back: the revision still moved
    with pytest.raises(ConnectorError) as refused:
        clm.set_assessment("c" * 64, "C-1001", "low", "s", contract_version="1")
    assert refused.value.code == "record_changed"
    assert fake.operations == {} and clm.current_assessment("C-1001") == (None, "3")


def test_a_dropped_reply_is_settled_by_reading_back_not_writing_again() -> None:
    fake, clm = org()
    key = "d" * 64
    fake.drop_reply_after_write = True
    with pytest.raises(SalesforceUnavailable):
        clm.set_assessment(key, "C-1001", "high", "s", contract_version="1")
    read = clm.operations.read(key, now=None)  # type: ignore[arg-type]
    assert read is not None and read["risk_level"] == "high" and len(fake.operations) == 1


def test_a_restore_puts_back_the_earlier_rating_or_none() -> None:
    fake, clm = org()
    clm.set_assessment("e" * 64, "C-1001", "low", "s", contract_version="1")
    reply = clm.restore_assessment("f" * 64, "C-1001", None, contract_version="2")
    assert reply == {
        "restore_id": "rs-ffffffffffff",
        "contract_id": "C-1001",
        "restored_level": None,
    }
    assert clm.current_assessment("C-1001") == (None, "3")
    with pytest.raises(ConnectorError, match="record_changed"):
        clm.restore_assessment(
            "g" * 64, "C-1001", {"risk_level": "low", "summary": "s"}, contract_version="2"
        )


# --- contract review on Salesforce --------------------------------------------------------------


FINDINGS = {"parties": [], "risk_level": "low", "flagged_clauses": [], "summary": "Capped."}


def with_file(fake: FakeSalesforce, contract_id: str = "C-1001") -> str:
    """An admin attaches the contract's file and names it (M37: runs read it, never an
    upload)."""
    document_id = fake.attach(contract_id, contract_text(1500).encode(), "TEXT")
    fake.name(contract_id, document_id)
    return document_id


def rating_plan(level: str = "low") -> dict[str, Any]:
    args = {"contract_id": "C-1001", "risk_level": level, "summary": "Capped liability."}
    return {"steps": [{"id": "rate", "tool": "crm.write_assessment", "args": args}]}


def desk(tmp_path: Path, clm: SalesforceCLM, plans: list[Any]) -> Any:
    return assemble(
        cr.bundle(tmp_path, clm=clm),
        stores=memory_stores(),
        signer=signer(),
        provider=FakeProvider([FINDINGS, *plans]),
        background=InlineBackground(),
    )


def approve(svc: Any, run_id: str) -> Any:
    (item,) = [i for i in svc.inbox(BOB) if i.run_id == run_id]
    svc.decide(BOB, item.approval_id, decision="approved", action_hash=item.action_hash)
    return svc.get_run(ALICE, run_id)


def test_with_only_documents_proved_the_rating_and_signature_are_only_prepared(
    tmp_path: Path,
) -> None:
    fake = FakeSalesforce(SEED)
    with_file(fake)
    clm = SalesforceCLM(
        SalesforceClient(fake_config(), transport=fake.transport()), document_bound=True
    )
    b = cr.bundle(tmp_path, clm=clm)
    assert {
        ("crm.write_assessment", "3.0.0"),
        cr.ASSESSMENT_4,
        ("crm.restore_assessment", "1.0.0"),
        ("crm.restore_assessment", "2.0.0"),
    } == cr.CONTRACT_WRITES
    assert b.prepare_only == {
        **{identity: "legal_reviewer" for identity in cr.CONTRACT_WRITES},
        cr.SIGNATURE: "legal_reviewer",
    }
    assert b.undoable == {}
    svc = desk(tmp_path, clm, [rating_plan()])
    run = svc.start_run(
        ALICE, objective="Rate C-1001", profile="contract_review", source_id="C-1001"
    )
    view = svc.get_run(ALICE, run.run_id)
    assert view.status == "waiting_for_person"  # handed to a legal reviewer to do by hand (M20)
    (step,) = view.steps
    assert (step.status, step.policy_outcome) == ("prepared", "needs_approval")
    assert [h.run_id for h in svc.handoffs(BOB)] == [run.run_id]
    assert fake.operations == {}  # GAWE never sent it


def test_once_proved_the_rating_is_written_and_read_back(tmp_path: Path) -> None:
    fake, _ = org()
    document_id = with_file(fake)
    client = SalesforceClient(fake_config(), transport=fake.transport())
    proved = {identity: NEEDED for identity in cr.CONTRACT_WRITES}
    clm = SalesforceCLM(client, guarantees=proved, document_bound=True)
    b = cr.bundle(tmp_path, clm=clm)
    assert b.prepare_only == {cr.SIGNATURE: "legal_reviewer"}
    assert b.undoable == {}  # nothing proved reversible yet
    svc = desk(tmp_path, clm, [rating_plan()])
    run = svc.start_run(
        ALICE, objective="Rate C-1001", profile="contract_review", source_id="C-1001"
    )
    reference = svc.get_run(ALICE, run.run_id).source_version
    assert reference is not None and reference.system == "salesforce"
    assert reference.document_id == document_id
    done = approve(svc, run.run_id)
    assert done.status == "completed" and done.steps[0].status == "succeeded"
    (evidence,) = svc.verification_evidence(ALICE, run.run_id)
    assert evidence.outcome == "agreement"
    assert clm.current_assessment("C-1001")[0] == {
        "risk_level": "low",
        "summary": "Capped liability.",
    }
    assert len(fake.operations) == 1


def test_gawe_clm_picks_the_contract_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GAWE_CLM", raising=False)
    assert type(cr.contract_system(cr.Ledger(tmp_path / "l.jsonl"))).__name__ == "MockCLM"
    monkeypatch.setenv("GAWE_CLM", "salesforce")
    for name in ("GAWE_SF_INSTANCE_URL", "GAWE_SF_CLIENT_ID", "GAWE_SF_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SalesforceConfigError):
        cr.bundle(tmp_path)
    monkeypatch.setenv("GAWE_SF_INSTANCE_URL", "https://acme.my.salesforce.com")
    monkeypatch.setenv("GAWE_SF_CLIENT_ID", "id")
    monkeypatch.setenv("GAWE_SF_CLIENT_SECRET", "secret")
    with pytest.raises(SalesforceConfigError, match="Developer Edition or sandbox"):
        cr.bundle(tmp_path)
    monkeypatch.setenv("GAWE_CLM", "oracle")
    with pytest.raises(ValueError, match="GAWE_CLM"):
        cr.bundle(tmp_path)


def test_the_mock_keeps_every_rule(tmp_path: Path) -> None:
    b = cr.bundle(tmp_path)
    assert b.prepare_only == {} and b.undoable == cr.UNDOABLE


def test_no_request_is_sent_anywhere_but_the_configured_host() -> None:
    hosts: list[str] = []
    fake = FakeSalesforce(SEED)

    def spy(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return fake.transport().handle_request(request)

    client = SalesforceClient(fake_config(), transport=httpx.MockTransport(spy))
    SalesforceCLM(client).deal_values()
    assert set(hosts) == {"gawe-test-dev-ed.develop.my.salesforce.com"}


# --- never production, the org half (S3) and failures between GAWE and the org -----------------


@pytest.mark.parametrize(
    ("org_type", "sandbox", "accepted"),
    [
        ("Developer Edition", False, "Developer Edition"),
        ("Enterprise Edition", True, "sandbox (Enterprise Edition)"),
    ],
)
def test_the_org_must_say_it_is_a_developer_edition_or_a_sandbox(
    org_type: str, sandbox: bool, accepted: str
) -> None:
    fake, clm = org()
    fake.organization_type, fake.is_sandbox = org_type, sandbox
    assert clm.check_org() == accepted


@pytest.mark.parametrize("org_type", ["Enterprise Edition", "Unlimited Edition", None])
def test_a_production_org_is_refused_whatever_its_host(org_type: str | None) -> None:
    fake, clm = org()
    fake.organization_type, fake.is_sandbox = org_type, False  # type: ignore[assignment]
    with pytest.raises(SalesforceConfigError, match="only connects to Developer Edition"):
        clm.check_org()


def test_an_org_without_the_endpoint_is_refused() -> None:
    fake = FakeSalesforce(SEED)
    inner = fake.transport()

    def no_org_endpoint(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/gawe/v1/org"):
            return httpx.Response(404, json=[{"errorCode": "NOT_FOUND"}])
        return inner.handle_request(request)

    client = SalesforceClient(fake_config(), transport=httpx.MockTransport(no_org_endpoint))
    with pytest.raises(SalesforceConfigError, match="GaweOrgEndpoint deployed"):
        SalesforceCLM(client).check_org()


def test_the_fault_transport_drops_a_reply_or_times_out_once() -> None:
    from gawe.connectors.salesforce.faults import FaultTransport

    fake = FakeSalesforce(SEED)
    faults = FaultTransport(fake.transport())
    clm = SalesforceCLM(SalesforceClient(fake_config(), transport=faults))
    faults.timeout_before_write = True
    with pytest.raises(SalesforceUnavailable):
        clm.set_assessment("t" * 64, "C-1001", "low", "s", contract_version="1")
    assert fake.operations == {} and faults.writes_sent == 0  # never sent
    faults.drop_reply_after_write = True
    with pytest.raises(SalesforceUnavailable):
        clm.set_assessment("u" * 64, "C-1001", "low", "s", contract_version="1")
    assert len(fake.operations) == 1 and faults.writes_sent == 1  # applied, reply lost
    assert clm.operations.read("u" * 64, now=None) is not None  # type: ignore[arg-type]
    assert (
        clm.set_assessment("v" * 64, "C-1001", "high", "s", contract_version="2")["risk_level"]
        == "high"
    )
