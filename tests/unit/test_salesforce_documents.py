"""M37 S5: a contract's own file in Salesforce, offline against the fake org.

These prove GAWE's side: choosing the file from the org's links and the named-file field, the
download's limit whatever size the org reports, the codes, preparation reading no bytes, startup
refusing Salesforce without the document probe, and the inventory. The org's triggers are proved
by its Apex tests and, live, by the `document_bound` probe (S6).
"""

import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from tests.fixtures.documents import contract_text, pdf, text_page
from tests.helpers import signer
from tests.unit.test_salesforce_connector import SEED

from gawe.admin.coverage import report
from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.errors import BadRequestError
from gawe.api.wiring import assemble, memory_stores
from gawe.apps import contract_review as cr
from gawe.apps.contract_review.documents import DocumentBinding
from gawe.connectors.salesforce import SalesforceClient, SalesforceCLM
from gawe.connectors.salesforce.documents import SalesforceDocuments
from gawe.connectors.salesforce.fake import FakeSalesforce, fake_config
from gawe.core.contract_documents import FileChoice, select
from gawe.core.document_attempts import DocumentAttempt
from gawe.core.guarantees import EVERY_WRITE
from gawe.core.preparation import PreparationError
from gawe.core.runs import RunRecord
from gawe.core.sources import SourceError
from gawe.llm.fake import FakeProvider

ALICE = Identity("t1", "alice", frozenset({"case_manager"}))
BOB = Identity("t1", "bob", frozenset({"legal_reviewer"}))
TEXT = contract_text(1500).encode()
FINDINGS = {"parties": [], "risk_level": "low", "flagged_clauses": [], "summary": "Capped."}
NEEDED = EVERY_WRITE | {"conditional_write"}


def org(**kw: Any) -> tuple[FakeSalesforce, SalesforceCLM]:
    fake = FakeSalesforce(SEED)
    client = SalesforceClient(fake_config(), transport=fake.transport(), sleep=lambda _s: None)
    return fake, SalesforceCLM(client, **kw)


def named(fake: FakeSalesforce, contract_id: str, data: bytes, kind: str = "TEXT") -> str:
    """An admin attaches the contract's file and names it (required with Salesforce)."""
    document_id = fake.attach(contract_id, data, kind)
    fake.name(contract_id, document_id)
    return document_id


def code(call: Any) -> str:
    with pytest.raises(SourceError) as refused:
        call()
    return refused.value.code


# --- choosing the file (D4 over Salesforce's links) ----------------------------------------------


def test_the_named_file_is_chosen_with_its_latest_version() -> None:
    fake, clm = org()
    doc = named(fake, "C-1001", TEXT, "TEXT")
    first = clm.documents.choose("C-1001")
    assert (first.document_id, first.label, first.size) == (doc, "TEXT", len(TEXT))
    assert first.md5 == hashlib.md5(TEXT).hexdigest()  # noqa: S324
    second = fake.new_version(doc, b"v2 " + TEXT)
    assert clm.documents.choose("C-1001").version_id == second != first.version_id


@pytest.mark.parametrize(
    "setup,expected",
    [
        ("none", "document_not_found"),
        ("one_unnamed", "document_not_named"),
        ("two_unnamed", "document_not_named"),
        ("named_elsewhere", "document_not_linked"),
        ("named_missing", "document_not_linked"),
        ("no_contract", "source_not_found"),
    ],
)
def test_the_choice_refuses_with_the_document_codes(setup: str, expected: str) -> None:
    fake, clm = org()
    contract = "C-1001"
    if setup == "one_unnamed":  # even the only file isn't read until it's named
        fake.attach(contract, TEXT)
    if setup == "two_unnamed":
        fake.attach(contract, TEXT)
        fake.attach(contract, TEXT)
    if setup == "named_elsewhere":
        fake.attach(contract, TEXT)
        fake.name(contract, fake.attach("C-1002", TEXT))
    if setup == "named_missing":
        fake.attach(contract, TEXT)
        fake.name(contract, "069000000999999AAA")
    if setup == "no_contract":
        contract = "C-9999"
    assert code(lambda: clm.documents.choose(contract)) == expected


def test_the_named_file_picks_among_several_even_by_its_15_character_id() -> None:
    fake, clm = org()
    fake.attach("C-1001", TEXT)
    chosen = fake.attach("C-1001", b"the contract " + TEXT)
    fake.name("C-1001", chosen[:15])  # what an admin may paste from the browser
    assert clm.documents.choose("C-1001").document_id == chosen


def test_a_hidden_second_file_cant_make_the_visible_one_the_contract() -> None:
    """Why the name is required (owner, 2026-12-06): a link GAWE can't see isn't returned, so
    without a name the visible file would look like the only one."""
    fake, clm = org()
    fake.attach("C-1001", TEXT)
    hidden = fake.attach("C-1001", b"the real contract " + TEXT)
    fake.hidden_links.add((fake.record_id("C-1001"), hidden))
    assert code(lambda: clm.documents.choose("C-1001")) == "document_not_named"
    fake.name("C-1001", hidden)
    assert code(lambda: clm.documents.choose("C-1001")) == "document_not_linked"


def test_a_file_linked_but_unreadable_is_an_outage_not_a_missing_document() -> None:
    fake, clm = org()
    doc = named(fake, "C-1001", TEXT)
    fake.unreadable_files.add(doc)
    assert code(lambda: clm.documents.choose("C-1001")) == "source_unavailable"


def test_a_duplicate_gawe_id_or_a_refused_query_is_an_outage() -> None:
    fake, clm = org()
    named(fake, "C-1001", TEXT)
    fake.contracts["C-1001-copy"] = {**fake.contracts["C-1001"], "Id": "800000000999999AAA"}
    original = fake._query

    def duplicated(request: httpx.Request) -> httpx.Response:
        response = original(request)
        url = unquote(str(request.url))
        if "LIMIT 2" in url and "Gawe_Document_Id__c" in url:
            body = response.json()
            body["records"] = body["records"] * 2
            return httpx.Response(200, json=body)
        return response

    fake._query = duplicated  # type: ignore[method-assign]
    assert code(lambda: clm.documents.choose("C-1001")) == "source_unavailable"
    fake._query = original  # type: ignore[method-assign]
    fake.fail_next_with = 403
    assert code(lambda: clm.documents.choose("C-1001")) == "source_unavailable"


# --- downloading (D8: REST, streamed, capped) ---------------------------------------------------


def test_the_chosen_version_is_downloaded_exactly() -> None:
    fake, clm = org()
    doc = named(fake, "C-1001", TEXT)
    choice = clm.documents.choose("C-1001")
    fake.new_version(doc, b"newer " + TEXT)  # after the choice: the run reads what it chose
    assert clm.documents.download(choice) == TEXT
    assert fake.downloads == [choice.version_id]


def test_a_file_reported_over_the_limit_is_never_downloaded() -> None:
    fake, _ = org()
    named(fake, "C-1001", TEXT)
    documents = SalesforceDocuments(
        SalesforceClient(fake_config(), transport=fake.transport()), max_bytes=1000
    )
    choice = documents.choose("C-1001")
    assert code(lambda: documents.download(choice)) == "document_too_large"
    assert fake.downloads == []


def test_a_lying_reported_size_still_stops_at_the_limit() -> None:
    fake, _ = org()
    named(fake, "C-1001", TEXT)
    choice = SalesforceDocuments(
        SalesforceClient(fake_config(), transport=fake.transport())
    ).choose("C-1001")
    fake.reported_sizes[choice.version_id] = 10
    documents = SalesforceDocuments(
        SalesforceClient(fake_config(), transport=fake.transport()), max_bytes=1000
    )
    lied = documents.choose("C-1001")
    assert lied.size == 10
    assert code(lambda: documents.download(lied)) == "document_too_large"


def test_an_endless_download_is_cut_off_without_reading_it_all() -> None:
    fake, _ = org()
    named(fake, "C-1001", TEXT)
    pulled = []

    class Endless(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            while True:
                pulled.append(1)
                yield b"x" * 4096

    inner = fake.transport()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/VersionData"):
            return httpx.Response(200, stream=Endless())
        return inner.handle_request(request)

    documents = SalesforceDocuments(
        SalesforceClient(fake_config(), transport=httpx.MockTransport(handler)), max_bytes=10_000
    )
    choice = FileChoice(*documents.choose("C-1001").__dict__.values())
    choice = FileChoice(choice.document_id, choice.version_id, choice.label, None, None)
    assert code(lambda: documents.download(choice)) == "document_too_large"
    assert len(pulled) <= 4  # 10 kB of 4 kB chunks, then the stream is closed


def test_bytes_that_dont_match_the_orgs_checksum_are_refused() -> None:
    fake, clm = org()
    doc = named(fake, "C-1001", TEXT)
    choice = clm.documents.choose("C-1001")
    version = fake.files[doc]["versions"][choice.version_id]
    fake.files[doc]["versions"][choice.version_id] = (b"tampered " + version[0], version[1])
    assert code(lambda: clm.documents.download(choice)) == "source_unavailable"


def test_a_refused_download_is_an_outage() -> None:
    fake, clm = org()
    doc = named(fake, "C-1001", TEXT)
    choice = clm.documents.choose("C-1001")
    fake.delete(doc)
    assert code(lambda: clm.documents.download(choice)) == "source_unavailable"
    bogus = FileChoice(choice.document_id, "../../x", "TEXT")
    assert code(lambda: clm.documents.download(bogus)) == "source_unavailable"


def test_a_pdf_from_salesforce_is_extracted_like_any_other() -> None:
    fake, clm = org(document_bound=True)
    named(fake, "C-1001", pdf([text_page(1500)]), "PDF")
    _, source = cr.document_wiring(clm)
    assert source is not None
    document = source.fetch("t1", "C-1001")
    assert document.ref.system == "salesforce" and document.ref.file_type == "pdf"
    assert document.ref.pages == 1 and "Supplier" in document.text


# --- preparation reads ids, never bytes (D3) ----------------------------------------------------


def run_for(clm: SalesforceCLM) -> RunRecord:
    _, source = cr.document_wiring(clm)
    assert source is not None
    return RunRecord(
        run_id="r",
        tenant_id="t1",
        acting_user_id="alice",
        objective="Review",
        profile="contract_review",
        source_id="C-1001",
        document_ref=source.fetch("t1", "C-1001").ref,
        created_at=datetime(2026, 12, 6, tzinfo=UTC),
    )


def test_preparation_compares_ids_and_never_downloads() -> None:
    fake, clm = org(document_bound=True)
    doc = named(fake, "C-1001", TEXT)
    run = run_for(clm)
    downloads = list(fake.downloads)
    binding = DocumentBinding(clm.documents, system="salesforce")
    binding.check(run)
    assert fake.downloads == downloads
    fake.new_version(doc, b"changed " + TEXT)
    with pytest.raises(PreparationError, match="document_changed"):
        binding.check(run)
    assert fake.downloads == downloads


def test_a_run_from_the_mock_is_never_checked_against_salesforce() -> None:
    fake, clm = org(document_bound=True)
    named(fake, "C-1001", TEXT)
    run = run_for(clm)
    assert run.document_ref is not None
    mock_ref = run.document_ref.model_copy(update={"system": "mock_clm"})
    other = run.model_copy(update={"document_ref": mock_ref})
    with pytest.raises(PreparationError, match="document_changed"):
        DocumentBinding(clm.documents, system="salesforce").check(other)


# --- startup (D1, D8) ---------------------------------------------------------------------------


def test_salesforce_reads_from_source_and_refuses_uploads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, clm = org(document_bound=True)
    monkeypatch.delenv("GAWE_CONTRACT_DOCUMENTS", raising=False)
    binding, source = cr.document_wiring(clm)
    assert binding is not None and binding.system == "salesforce"
    assert source is not None and source.system == "salesforce"
    assert cr.PROFILE_NAME in cr.bundle(tmp_path, clm=clm).sources
    with pytest.raises(ValueError, match="upload is refused"):
        cr.bundle(tmp_path, clm=clm, documents="upload")
    monkeypatch.setenv("GAWE_CONTRACT_DOCUMENTS", "upload")
    with pytest.raises(ValueError, match="upload is refused"):
        cr.bundle(tmp_path, clm=clm)


def test_salesforce_refuses_to_start_without_the_document_probe(tmp_path: Path) -> None:
    _, clm = org(guarantees={identity: NEEDED for identity in cr.CONTRACT_WRITES})
    with pytest.raises(ValueError, match="document_bound"):
        cr.bundle(tmp_path, clm=clm)
    proof = {
        "org_check": "Developer Edition",
        "guarantees": {"conditional_write": "pass", "document_bound": "fail"},
    }
    fake = FakeSalesforce(SEED)
    failed = SalesforceCLM.from_proof(
        SalesforceClient(fake_config(), transport=fake.transport()), proof
    )
    with pytest.raises(ValueError, match="document_bound"):
        cr.bundle(tmp_path, clm=failed)


def test_the_mock_keeps_upload_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GAWE_CONTRACT_DOCUMENTS", raising=False)
    assert cr.bundle(tmp_path).sources == {}


# --- end to end with the fake -------------------------------------------------------------------


def desk(tmp_path: Path, clm: SalesforceCLM) -> Any:
    plan = {
        "steps": [
            {
                "id": "rate",
                "tool": "crm.write_assessment",
                "args": {"contract_id": "C-1001", "risk_level": "low", "summary": "Capped."},
            }
        ]
    }
    return assemble(
        cr.bundle(tmp_path, clm=clm),
        stores=memory_stores(),
        signer=signer(),
        provider=FakeProvider([FINDINGS, plan]),
        background=InlineBackground(),
    )


def approve(svc: Any, run_id: str) -> Any:
    (item,) = [i for i in svc.inbox(BOB) if i.run_id == run_id]
    svc.decide(BOB, item.approval_id, decision="approved", action_hash=item.action_hash)
    return svc.get_run(ALICE, run_id)


def test_a_new_version_while_the_rating_waits_for_approval_stops_the_write(
    tmp_path: Path,
) -> None:
    fake, clm = org(
        guarantees={identity: NEEDED for identity in cr.CONTRACT_WRITES}, document_bound=True
    )
    doc = named(fake, "C-1001", TEXT)
    svc = desk(tmp_path, clm)
    run = svc.start_run(
        ALICE, objective="Rate C-1001", profile="contract_review", source_id="C-1001"
    )
    assert svc.get_run(ALICE, run.run_id).status == "paused_for_approval"
    fake.new_version(doc, b"replaced " + TEXT)  # someone replaces the contract's file
    done = approve(svc, run.run_id)
    # Preparation bound the revision before approval; the new version moved it (the trigger),
    # so the guarded write refused.
    assert (done.steps[0].status, done.steps[0].error) == ("failed", "record_changed")
    assert fake.operations == {}  # nothing was written
    # The refusal says what moved: the run's file, not a field (found in S6's browser check).
    document = done.steps[0].record_evidence.document
    assert document is not None and document.state == "changed"
    assert (document.run_document_id, document.run_version_id) == (
        doc,
        done.source_version.version_id,
    )
    assert document.current_document_id == doc
    assert document.current_version_id == fake.files[doc]["latest"] != document.run_version_id


def refused_run(tmp_path: Path, change: Any) -> Any:
    fake, clm = org(
        guarantees={identity: NEEDED for identity in cr.CONTRACT_WRITES}, document_bound=True
    )
    doc = named(fake, "C-1001", TEXT)
    svc = desk(tmp_path, clm)
    run = svc.start_run(
        ALICE, objective="Rate C-1001", profile="contract_review", source_id="C-1001"
    )
    change(fake, doc)
    done = approve(svc, run.run_id)
    assert done.steps[0].error == "record_changed"
    return done.steps[0].record_evidence


def test_a_refusal_from_a_field_edit_says_the_file_is_unchanged(tmp_path: Path) -> None:
    evidence = refused_run(tmp_path, lambda fake, doc: fake.edit("C-1001", deal_value=46000))
    assert evidence.document is not None and evidence.document.state == "unchanged"
    assert any(r.state == "changed" for r in evidence.records)  # the deal value says why


def test_a_refusal_after_the_name_was_cleared_says_why_the_file_is_unknown(
    tmp_path: Path,
) -> None:
    evidence = refused_run(tmp_path, lambda fake, doc: fake.name("C-1001", None))
    document = evidence.document
    assert document is not None and document.state == "unavailable"
    assert document.reason == "document_not_named" and document.current_version_id is None


def test_a_refusal_reads_the_files_ids_and_never_downloads(tmp_path: Path) -> None:
    seen: list[Any] = []

    def change(fake: Any, doc: str) -> None:
        seen.append(fake)
        fake.new_version(doc, b"replaced " + TEXT)

    evidence = refused_run(tmp_path, change)
    assert evidence.document is not None and evidence.document.state == "changed"
    assert len(seen[0].downloads) == 1  # only the run's own read at the start


def test_a_contract_without_a_file_is_refused_and_counted(tmp_path: Path) -> None:
    _, clm = org(document_bound=True)
    stores = memory_stores()
    svc = assemble(
        cr.bundle(tmp_path, clm=clm),
        stores=stores,
        signer=signer(),
        provider=FakeProvider([]),
        background=InlineBackground(),
    )
    with pytest.raises(BadRequestError, match="document_not_found"):
        svc.start_run(ALICE, objective="Rate", profile="contract_review", source_id="C-1001")
    (attempt,) = stores.attempts.for_tenant("t1")
    assert (attempt.outcome, attempt.code) == ("refused", "document_not_found")


# --- the inventory and coverage (D10) -----------------------------------------------------------


def test_the_inventory_is_every_contract_with_a_gawe_id() -> None:
    _, clm = org()
    assert clm.contract_ids() == sorted(SEED)


def test_coverage_over_salesforce_shows_accepted_but_unrated_contracts() -> None:
    _, clm = org()
    stores = memory_stores()
    at = datetime(2026, 12, 6, tzinfo=UTC)
    stores.attempts.add(
        DocumentAttempt(
            attempt_id="a",
            tenant_id="t1",
            profile=cr.PROFILE_NAME,
            source_id="C-1002",
            outcome="accepted",
            run_id="r1",
            acting_user_id="alice",
            created_at=at,
        )
    )
    result = report(clm, stores, "t1")
    statuses = {row.contract_id: row.status for row in result.contracts}
    assert statuses["C-1002"] == "accepted, no confirmed rating since"
    assert {s for c, s in statuses.items() if c != "C-1002"} == {"never tried (API)"}


def test_salesforce_files_never_leave_text_in_the_reference() -> None:
    fake, clm = org(document_bound=True)
    named(fake, "C-1001", TEXT)
    reference = run_for(clm).document_ref
    assert reference is not None
    assert "Supplier" not in reference.model_dump_json()
    assert select(clm.documents, "C-1001").data == TEXT
