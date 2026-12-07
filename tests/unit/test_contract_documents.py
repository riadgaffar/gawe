"""M37 S3: binding a run to its contract and the selected version, without live systems."""

import io
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.fixtures.documents import contract_text, pdf, text_ops
from tests.helpers import signer

from gawe.admin.coverage import render, report
from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.errors import BadRequestError
from gawe.api.wiring import assemble, load_app_rules, memory_stores
from gawe.apps import contract_review as app
from gawe.apps.contract_review.documents import ContractSource
from gawe.apps.contract_review.record_preparation import (
    AssessmentPreparer,
    ContractRecordPreparer,
    ContractSnapshotPreparer,
)
from gawe.connectors.base import ConnectorError, Ledger
from gawe.connectors.mock_clm import MockCLM
from gawe.core.contract_documents import choose_document
from gawe.core.document_attempts import DocumentAttempt
from gawe.core.preparation import PreparationError
from gawe.core.runs import RunRecord
from gawe.core.sources import SourceError
from gawe.core.statemachine import StepStatus
from gawe.llm.fake import FakeProvider

WHO = Identity("t1", "alice", frozenset({"case_manager"}))
FINDINGS = {"parties": [], "risk_level": "medium", "flagged_clauses": [], "summary": "Review"}
NOW = datetime(2026, 12, 5, tzinfo=UTC)
ARGS = {"contract_id": "C-1001", "risk_level": "medium", "summary": "Review"}


@pytest.fixture
def clm(tmp_path: Path) -> MockCLM:
    return MockCLM.from_seed(app.HERE / "samples/clm_seed.json", Ledger(tmp_path / "ledger.jsonl"))


def run_for(clm: MockCLM) -> RunRecord:
    document = ContractSource(clm.documents).fetch("t1", "C-1001")
    return RunRecord(
        run_id="r",
        tenant_id="t1",
        acting_user_id="alice",
        objective="Review",
        profile="contract_review",
        source_id="C-1001",
        document_ref=document.ref,
        created_at=NOW,
    )


@pytest.mark.parametrize(
    "named,links,code",
    [
        (None, [], "document_not_found"),
        (None, ["a", "b"], "document_ambiguous"),
        ("c", ["a", "b"], "document_not_linked"),
    ],
)
def test_selection_refusals(named: str | None, links: list[str], code: str) -> None:
    with pytest.raises(SourceError, match=code):
        choose_document(named, links)


def test_named_and_only_file_selection() -> None:
    assert choose_document("b", ["a", "b"]) == "b"
    assert choose_document(None, ["a"]) == "a"


def test_seeded_files_persist_without_resurrecting_unlinked_files(
    clm: MockCLM, tmp_path: Path
) -> None:
    assert clm.contract_ids() == ["C-1001", "C-1002", "C-1003", "C-1004"]
    for cid in clm.contract_ids():
        assert clm.documents.select(cid).data
    original = clm.documents.select("C-1001")
    clm.documents.unlink("C-1001", original.document_id)
    reopened = MockCLM.from_seed(
        app.HERE / "samples/clm_seed.json", Ledger(tmp_path / "ledger.jsonl")
    )
    with pytest.raises(SourceError, match="document_not_found"):
        reopened.documents.select("C-1001")
    assert reopened.documents.select("C-1002") == clm.documents.select("C-1002")


@pytest.mark.parametrize("mutation", ["attach", "link", "unlink", "replace", "name", "delete"])
def test_each_document_mutation_moves_revision(clm: MockCLM, mutation: str) -> None:
    a = clm.documents.select("C-1001").document_id
    b = clm.documents.select("C-1002").document_id
    old = clm.contract_version("C-1001")
    if mutation == "attach":
        clm.documents.attach("C-1001", b"another")
    elif mutation == "link":
        clm.documents.link("C-1001", b)
    elif mutation == "unlink":
        clm.documents.unlink("C-1001", a)
    elif mutation == "replace":
        clm.documents.replace(a, b"changed")
    elif mutation == "name":
        clm.documents.name("C-1001", a)
    else:
        clm.documents.delete(a)
    assert clm.contract_version("C-1001") != old


def test_shared_file_moves_both_revisions(clm: MockCLM) -> None:
    a = clm.documents.select("C-1001").document_id
    clm.documents.link("C-1002", a)
    before = [clm.contract_version(c) for c in ("C-1001", "C-1002")]
    clm.documents.replace(a, b"new")
    assert all(
        clm.contract_version(c) != r for c, r in zip(("C-1001", "C-1002"), before, strict=True)
    )


def test_failed_revision_bump_rolls_back_document_mutation(
    clm: MockCLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = clm.documents.select("C-1001")
    revision = clm.contract_version("C-1001")

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("injected revision failure")

    with monkeypatch.context() as patch:
        patch.setattr(clm.contracts, "update_in", broken)
        with pytest.raises(RuntimeError):
            clm.documents.replace(before.document_id, b"bad")
    assert clm.documents.select("C-1001") == before
    assert clm.contract_version("C-1001") == revision


@pytest.mark.parametrize("kind", ["record", "assessment", "snapshot", "signature"])
def test_every_preparer_rechecks_document_after_revision(
    clm: MockCLM, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = run_for(clm)
    source = ContractSource(clm.documents)
    preparer = {
        "record": ContractRecordPreparer(clm, source),
        "assessment": AssessmentPreparer(clm, source),
        "snapshot": ContractSnapshotPreparer(clm, assessment=True, source=source),
        "signature": ContractSnapshotPreparer(clm, assessment=False, source=source),
    }[kind]
    calls = []
    original_record, original_choose = clm.contracts.get, clm.documents.choose

    def after_read(value: Any) -> Any:
        calls.append("read")
        if len(calls) == 1:
            clm.documents.replace(run.document_ref.document_id, b"changed")
        return value

    monkeypatch.setattr(clm.contracts, "get", lambda cid: after_read(original_record(cid)))
    monkeypatch.setattr(clm.documents, "choose", lambda cid: after_read(original_choose(cid)))
    with pytest.raises(PreparationError, match="document_changed"):
        preparer(ARGS, reapproval=False, run=run)
    assert len(calls) == 2
    assert clm.operations.records() == []


@pytest.mark.parametrize(
    "change,code",
    [
        ("version", "document_changed"),
        ("choice", "document_changed"),
        ("ambiguous", "document_ambiguous"),
        ("unlink", "document_not_linked"),
        ("unlinked_choice", "document_not_linked"),
        ("delete", "document_not_found"),
    ],
)
def test_preparation_reselects_the_current_file(clm: MockCLM, change: str, code: str) -> None:
    run = run_for(clm)
    a = run.document_ref.document_id
    if change == "version":
        clm.documents.replace(a, b"changed")
    elif change in {"choice", "ambiguous"}:
        b = clm.documents.attach("C-1001", b"other")
        if change == "choice":
            clm.documents.name("C-1001", b)
    elif change == "unlink":
        clm.documents.name("C-1001", a)
        clm.documents.unlink("C-1001", a)
    elif change == "unlinked_choice":
        clm.documents.name("C-1001", clm.documents.select("C-1002").document_id)
    else:
        clm.documents.delete(a)
    with pytest.raises(PreparationError, match=code):
        ContractSnapshotPreparer(clm, assessment=True, source=ContractSource(clm.documents))(
            ARGS, reapproval=False, run=run
        )
    assert clm.operations.records() == []


def test_change_after_preparation_refuses_guarded_write(clm: MockCLM) -> None:
    run = run_for(clm)
    prepared = ContractSnapshotPreparer(clm, assessment=True, source=ContractSource(clm.documents))(
        ARGS, reapproval=False, run=run
    )
    clm.before_guarded_write = lambda: clm.documents.replace(
        run.document_ref.document_id, b"changed"
    )
    with pytest.raises(ConnectorError, match="record_changed"):
        clm.set_assessment(
            "key", **ARGS, contract_version=prepared.args["record"]["contract_version"]
        )
    assert clm.operations.records() == []


class Desk:
    def __init__(
        self,
        path: Path,
        clm: MockCLM,
        steps: list[dict[str, Any]],
        *,
        mode: str = "source",
        mutate_bundle: Any = None,
    ) -> None:
        self.now = NOW
        self.stores = memory_stores()
        self.bundle = app.bundle(path, clm=clm, documents=mode)
        if mutate_bundle:
            self.bundle = mutate_bundle(self.bundle)
        self.service = assemble(
            self.bundle,
            stores=self.stores,
            signer=signer(),
            provider=FakeProvider([FINDINGS, {"steps": steps}]),
            background=InlineBackground(),
            clock=lambda: self.now,
        )

    def start(self, **kwargs: Any) -> Any:
        return self.service.start_run(WHO, objective="Review", profile="contract_review", **kwargs)


def step(tool: str = "crm.write_assessment", args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": "action",
        "tool": tool,
        "args": args if args is not None else ARGS,
        "depends_on": [],
    }


@pytest.mark.parametrize(
    "tool,args",
    [
        ("clm.get_contract", {"contract_id": "C-1002"}),
        ("crm.write_assessment", {**ARGS, "contract_id": "C-1002"}),
        (
            "esign.send_for_signature",
            {"contract_id": "C-1002", "signer_email": "legal@acme.example", "deal_value": 45000},
        ),
    ],
)
def test_wrong_contract_is_refused_before_preparation_or_tool(
    tmp_path: Path, clm: MockCLM, tool: str, args: dict[str, Any]
) -> None:
    called = []

    def forbidden(*args: Any, **kw: Any) -> Any:
        called.append(True)
        raise AssertionError("must not prepare or fetch")

    def patch(bundle: Any) -> Any:
        return replace(
            bundle,
            tools={**bundle.tools, tool: forbidden},
            preparers={
                key: forbidden if key[0] == tool else value
                for key, value in bundle.preparers.items()
            },
        )

    d = Desk(tmp_path, clm, [step(tool, args)], mutate_bundle=patch)
    run = d.start(source_id="C-1001")
    assert d.stores.steps.get(run.run_id, "action").error == "wrong_contract"
    assert called == []


def test_ref_to_another_contract_is_checked_after_resolution(tmp_path: Path, clm: MockCLM) -> None:
    clm.output_overrides["C-1001"] = {"contract_id": "C-1002"}
    first = {
        "id": "read",
        "tool": "clm.get_contract",
        "args": {"contract_id": "C-1001"},
        "depends_on": [],
    }
    second = step(args={**ARGS, "contract_id": {"$ref": "read.output.contract_id"}})
    second["depends_on"] = ["read"]
    d = Desk(tmp_path, clm, [first, second])
    run = d.start(source_id="C-1001")
    assert d.stores.steps.get(run.run_id, "action").error == "wrong_contract"
    assert clm.operations.records() == []


@pytest.mark.parametrize(
    "declaration", [{"missing": "contract_id"}, {"clm.get_contract": "missing"}]
)
def test_startup_checks_source_declarations(tmp_path: Path, declaration: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="source argument"):
        load_app_rules(replace(app.bundle(tmp_path), source_arguments=declaration))


def test_upload_default_and_source_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GAWE_CONTRACT_DOCUMENTS", raising=False)
    assert app.bundle(tmp_path).sources == {}
    monkeypatch.setenv("GAWE_CONTRACT_DOCUMENTS", "source")
    assert "contract_review" in app.bundle(tmp_path).sources
    monkeypatch.setenv("GAWE_CONTRACT_DOCUMENTS", "other")
    with pytest.raises(ValueError, match="GAWE_CONTRACT_DOCUMENTS"):
        app.bundle(tmp_path)


def test_upload_run_is_unchanged(tmp_path: Path, clm: MockCLM) -> None:
    d = Desk(tmp_path, clm, [step(args={**ARGS, "contract_id": "C-1002"})], mode="upload")
    run = d.start(document="Uploaded contract")
    assert d.stores.steps.get(run.run_id, "action").status is StepStatus.SUCCEEDED
    assert d.stores.attempts.for_tenant("t1") == []


def test_source_pdf_flows_through_extraction_and_confirmed_rating(
    tmp_path: Path, clm: MockCLM
) -> None:
    did = clm.documents.select("C-1001").document_id
    data = pdf([text_ops(contract_text(800))])
    version = clm.documents.replace(did, data, "pdf")
    d = Desk(tmp_path, clm, [step()])
    run = d.start(source_id="C-1001")
    ref = d.stores.runs.get(run.run_id).document_ref
    assert (ref.document_id, ref.version_id, ref.file_type, ref.pages) == (did, version, "pdf", 1)
    assert d.stores.steps.get(run.run_id, "action").status is StepStatus.SUCCEEDED
    coverage = report(clm, d.stores, "t1")
    assert coverage.accepted == 1 and coverage.refusal_rate == 0
    assert coverage.contracts[0].rating.level == "medium"
    assert sum(r.never_tried for r in coverage.contracts) == 3


def test_source_refusal_records_coverage_without_a_run(tmp_path: Path, clm: MockCLM) -> None:
    did = clm.documents.select("C-1001").document_id
    clm.documents.unlink("C-1001", did)
    d = Desk(tmp_path, clm, [])
    with pytest.raises(BadRequestError, match="document_not_found"):
        d.start(source_id="C-1001")
    assert d.stores.runs.list_for_tenant("t1") == []
    coverage = report(clm, d.stores, "t1")
    assert coverage.refused == {"document_not_found": 1}
    assert coverage.refusal_rate == 1 and coverage.contracts[0].unresolved
    with pytest.raises(BadRequestError):
        d.start(source_id="C-1001", document="upload")
    assert report(clm, d.stores, "t1").total == 1


def refusal(
    stores: Any,
    *,
    at: datetime,
    tenant: str = "t1",
    profile: str = "contract_review",
    cid: str = "C-1001",
) -> None:
    stores.attempts.add(
        DocumentAttempt(
            attempt_id=f"{tenant}-{profile}-{at.isoformat()}",
            tenant_id=tenant,
            profile=profile,
            source_id=cid,
            outcome="refused",
            code="document_not_found",
            acting_user_id="alice",
            created_at=at,
        )
    )


def test_coverage_keeps_latest_attempt_and_rating_separate(tmp_path: Path, clm: MockCLM) -> None:
    d = Desk(tmp_path, clm, [step()])
    d.start(source_id="C-1001")
    refusal(d.stores, at=NOW + timedelta(hours=1))
    result = report(clm, d.stores, "t1")
    assert result.contracts[0].rating.level == "medium" and result.contracts[0].unresolved
    assert result.total == 2 and result.refusal_rate == 0.5
    # A period changes counts, never erases earlier unresolved facts.
    recent = report(clm, d.stores, "t1", since=NOW + timedelta(days=1))
    assert recent.total == 0 and recent.refusal_rate is None
    assert recent.contracts[0].unresolved
    out = io.StringIO()
    render(recent, "t1", out)
    assert "API source starts only" in out.getvalue() and "visible to GAWE only" in out.getvalue()
    assert "n/a" in out.getvalue() and "medium" in out.getvalue()


def test_confirmed_rating_after_refusal_resolves_it(tmp_path: Path, clm: MockCLM) -> None:
    # The later write is an uploaded run: it resolves a refusal, but is not a source attempt.
    d = Desk(tmp_path, clm, [step()], mode="upload")
    refusal(d.stores, at=NOW - timedelta(hours=1))
    d.start(document="contract")
    row = report(clm, d.stores, "t1").contracts[0]
    assert row.attempt.outcome == "refused" and row.rating is not None and not row.unresolved


def test_coverage_excludes_other_tenants_profiles_and_invisible_records(
    tmp_path: Path, clm: MockCLM
) -> None:
    d = Desk(tmp_path, clm, [])
    refusal(d.stores, at=NOW, tenant="other")
    refusal(d.stores, at=NOW, profile="it_access")
    refusal(d.stores, at=NOW + timedelta(seconds=1), cid="C-9999")
    result = report(clm, d.stores, "t1")
    assert result.total == 0 and all(r.never_tried for r in result.contracts)


@pytest.mark.parametrize("outcome", ["prepared", "unavailable", "disagreement"])
def test_accepted_is_not_rated(tmp_path: Path, clm: MockCLM, outcome: str) -> None:
    args = {**ARGS, "risk_level": "low"} if outcome == "prepared" else ARGS
    if outcome == "unavailable":
        clm.operations.visible_at = NOW + timedelta(days=1)
    elif outcome == "disagreement":
        clm.operations.applied_override["risk_level"] = "high"
    d = Desk(tmp_path, clm, [step(args=args)])
    d.start(source_id="C-1001")
    result = report(clm, d.stores, "t1")
    assert result.accepted == 1 and result.contracts[0].rating is None


def test_source_missing_record_and_outage_codes(
    clm: MockCLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = ContractSource(clm.documents)
    with pytest.raises(SourceError, match="source_not_found"):
        source.fetch("t1", "missing")

    def broken(*args: Any, **kw: Any) -> Any:
        raise sqlite3.OperationalError("private database detail")

    monkeypatch.setattr(clm.contracts, "transaction", broken)
    with pytest.raises(SourceError, match="^source_unavailable$"):
        source.fetch("t1", "C-1001")


def test_restore_tool_is_bound_even_before_its_undo_preparer(tmp_path: Path, clm: MockCLM) -> None:
    from gawe.core.records import StepRecord

    d = Desk(tmp_path, clm, [])
    run = run_for(clm)
    d.stores.runs.add(run)
    d.stores.steps.add(
        StepRecord(
            run_id=run.run_id,
            step_id="restore",
            tool="crm.restore_assessment",
            tool_version="2.0.0",
            args_template={"contract_id": "C-1002"},
            status=StepStatus.READY,
        )
    )
    d.service._orch._evaluate_policy(run, d.stores.steps.get(run.run_id, "restore"))
    assert d.stores.steps.get(run.run_id, "restore").error == "wrong_contract"
    assert clm.operations.records() == []


def test_source_requires_the_original_reference(clm: MockCLM) -> None:
    run = run_for(clm)
    source = ContractSource(clm.documents)
    with pytest.raises(PreparationError, match="document_changed"):
        source.check(run.model_copy(update={"document_ref": None}))
    with pytest.raises(PreparationError, match="document_changed"):
        source.check(
            run.model_copy(
                update={"document_ref": run.document_ref.model_copy(update={"system": "other"})}
            )
        )


def test_docx_source_and_extraction_refusal(clm: MockCLM) -> None:
    from tests.fixtures.documents import docx

    original = clm.documents.select("C-1001")
    source = ContractSource(clm.documents)
    data = docx("<w:p><w:r><w:t>Contract clause</w:t></w:r></w:p>")
    clm.documents.replace(original.document_id, data, "docx")
    document = source.fetch("t1", "C-1001")
    assert "Contract clause" in document.text and document.ref.file_type == "docx"
    clm.documents.replace(original.document_id, b"not a PDF", "pdf")
    with pytest.raises(SourceError, match="^document_type_mismatch$"):
        source.fetch("t1", "C-1001")


def test_coverage_cli_parses_dates_before_connecting() -> None:
    from gawe.admin.__main__ import _parser

    args = _parser().parse_args(["coverage", "--tenant", "t1", "--since", "2026-12-05"])
    assert args.since == NOW
    with pytest.raises(SystemExit):
        _parser().parse_args(["coverage", "--since", "not-a-date"])


def test_sourced_run_still_checks_document_after_restart_in_upload_mode(
    tmp_path: Path, clm: MockCLM
) -> None:
    run = run_for(clm)
    clm.documents.replace(run.document_ref.document_id, b"changed after source run started")
    upload_bundle = app.bundle(tmp_path, clm=clm, documents="upload")
    assert upload_bundle.sources == {}
    with pytest.raises(PreparationError, match="document_changed"):
        upload_bundle.preparers[app.ASSESSMENT_4](ARGS, reapproval=True, run=run)


def test_every_tool_that_takes_a_contract_is_bound_to_the_runs_contract(tmp_path: Path) -> None:
    """A new contract tool that forgot its declaration would skip the one-contract check."""
    declared = app.bundle(tmp_path).source_arguments
    for manifest in app.MANIFESTS:
        schema = manifest.proposal_schema or manifest.input_schema
        if "contract_id" in schema.get("properties", {}):
            assert declared.get(manifest.name) == "contract_id", manifest.name
    assert set(declared) <= {m.name for m in app.MANIFESTS}
