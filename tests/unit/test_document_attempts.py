"""M37 S2: which document version a run read, and every attempt to start one (D10).

The IT-access desk stands in for any sourced profile: its ticket system is a DocumentSource. A
fetch is swapped for one that refuses with a chosen code, to see what the caller gets back and
what coverage records.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from tests.helpers import signer

from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.errors import BadRequestError, TooManyRequestsError
from gawe.api.wiring import assemble, memory_stores
from gawe.apps import it_access as ia
from gawe.connectors.mock_tickets import MockTickets
from gawe.core.audit import AuditLog
from gawe.core.document_attempts import DocumentAttempt, InMemoryAttemptStore
from gawe.core.documents import CODES as EXTRACTION_CODES
from gawe.core.models import AuditEvent
from gawe.core.sources import BUSY, COVERAGE_CODES, OUTAGE, SourceError, text_document
from gawe.core.telemetry import InMemoryTelemetry
from gawe.llm.fake import FakeProvider

AGENT = Identity("t1", "ivy", frozenset({"it_agent"}))
OTHER = Identity("t2", "olga", frozenset({"it_agent"}))
DANA = "dana.ortiz@acme.example"
MARKER = "zq-document-text-marker"
FINDINGS = {"requester_email": DANA, "system": "wiki", "level": "read", "justification": "Runbook"}
PLAN = {
    "steps": [
        {
            "id": "grant",
            "tool": "iam.grant_access",
            "args": {"email": DANA, "system": "wiki", "level": "read"},
            "depends_on": [],
        }
    ]
}
T0 = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)


@pytest.fixture
def payloads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Every audit payload recorded (the log keeps only their hashes)."""
    seen: list[tuple[str, dict[str, Any]]] = []
    original = AuditLog.record

    def record(
        self: AuditLog, run_id: str, type: str, actor: str, payload: Any = None, **kw: Any
    ) -> AuditEvent:
        seen.append((type, dict(payload or {})))
        return original(self, run_id, type, actor, payload, **kw)

    monkeypatch.setattr(AuditLog, "record", record)
    return seen


def created(payloads: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    return [p for t, p in payloads if t == "run.created"]


class Desk:
    def __init__(self, path: Path, script: list[Any] | None = None) -> None:
        self.tickets = MockTickets.in_state_dir(path)
        self.stores = memory_stores()
        self.telemetry = InMemoryTelemetry()
        self.now = T0
        self.service = assemble(
            ia.bundle(path, tickets=self.tickets),
            stores=self.stores,
            signer=signer(),
            provider=FakeProvider(script if script is not None else [FINDINGS, PLAN]),
            background=InlineBackground(),
            telemetry=self.telemetry,
            clock=self.clock,
        )

    def clock(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now

    def file(self, who: Identity = AGENT, ticket_id: str = "AR-1") -> str:
        self.tickets.create(
            who.tenant_id, ticket_id, submitted_by=DANA, channel="portal", body=MARKER
        )
        return ticket_id

    def refuse_with(self, monkeypatch: pytest.MonkeyPatch, code: str) -> None:
        def fetch(tenant_id: str, source_id: str) -> Any:
            raise SourceError(code)

        monkeypatch.setattr(self.tickets, "fetch", fetch)

    def start(self, who: Identity = AGENT, **kw: Any) -> Any:
        return self.service.start_run(
            who, objective="Process the request", profile="it_access", **kw
        )

    def attempts(self, tenant: str = "t1") -> list[DocumentAttempt]:
        return self.stores.attempts.for_tenant(tenant)

    def counts(self) -> list[dict[str, Any]]:
        return [
            dict(attrs)
            for name, _value, attrs in self.telemetry.counts
            if name == "gawe.document.attempts"
        ]


# --- the run's document reference ---------------------------------------------------------------


def test_an_it_access_run_records_the_ticket_version_it_read(
    tmp_path: Path, payloads: list[tuple[str, dict[str, Any]]]
) -> None:
    d = Desk(tmp_path)
    started = d.start(source_id=d.file())
    expected = text_document("tickets", "AR-1", "x", MARKER).ref
    run = d.stores.runs.get(started.run_id)
    assert run.document_ref is not None
    assert run.document_ref.model_dump(exclude={"version_id"}) == expected.model_dump(
        exclude={"version_id"}
    )
    view = d.service.get_run(AGENT, started.run_id)
    assert view.status == "completed"  # the reference outlives the run's text
    assert view.source_version is not None and view.source_version.sha256 == expected.sha256
    assert created(payloads)[0]["document_ref"] == run.document_ref.model_dump()


def test_an_uploaded_run_has_no_document_reference(
    tmp_path: Path, payloads: list[tuple[str, dict[str, Any]]]
) -> None:
    from gawe.apps import contract_review

    service = assemble(
        contract_review.bundle(tmp_path),
        stores=(stores := memory_stores()),
        signer=signer(),
        provider=FakeProvider([RuntimeError("no model in this test")]),
        background=InlineBackground(),
    )
    who = Identity("t1", "alice", frozenset({"case_manager"}))
    started = service.start_run(who, objective="Review", profile="contract_review", document="x")
    assert stores.runs.get(started.run_id).document_ref is None
    assert "document_ref" not in created(payloads)[0]
    assert stores.attempts.for_tenant("t1") == []  # an upload is not a source attempt


def test_no_view_error_or_audit_event_carries_the_document_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payloads: list[tuple[str, dict[str, Any]]]
) -> None:
    d = Desk(tmp_path)
    started = d.start(source_id=d.file())
    view = d.service.get_run(AGENT, started.run_id)
    assert MARKER not in view.model_dump_json()
    assert payloads and MARKER not in json.dumps(payloads, default=str)
    assert MARKER not in json.dumps([a.model_dump(mode="json") for a in d.attempts()])
    d.refuse_with(monkeypatch, "document_has_images")
    with pytest.raises(BadRequestError) as refused:
        d.start(source_id="AR-1")
    assert MARKER not in str(refused.value)


# --- refusals reaching the caller ---------------------------------------------------------------


@pytest.mark.parametrize("code", sorted(COVERAGE_CODES | {OUTAGE, "source_not_found"}))
def test_each_refusal_reaches_the_caller_as_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    d = Desk(tmp_path, script=[])
    d.file()
    d.refuse_with(monkeypatch, code)
    with pytest.raises(BadRequestError) as refused:
        d.start(source_id="AR-1")
    assert str(refused.value) == f"source record unavailable: {code}"
    assert d.stores.runs.list_for_tenant("t1") == []


def test_a_busy_extractor_is_too_many_requests_with_a_retry_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = Desk(tmp_path, script=[])
    d.file()
    d.refuse_with(monkeypatch, BUSY)
    with pytest.raises(TooManyRequestsError) as busy:
        d.start(source_id="AR-1")
    assert busy.value.retry_after == 5 and busy.value.status == 429
    assert d.stores.runs.list_for_tenant("t1") == []


def test_the_coverage_codes_are_the_document_codes() -> None:
    assert BUSY not in COVERAGE_CODES and OUTAGE not in COVERAGE_CODES
    assert {"source_not_found", "source_unreadable"}.isdisjoint(COVERAGE_CODES)
    assert EXTRACTION_CODES - {BUSY} <= COVERAGE_CODES
    assert {
        "document_not_found",
        "document_ambiguous",
        "document_not_linked",
        "document_not_named",
    } <= COVERAGE_CODES


# --- attempts recorded for coverage -------------------------------------------------------------


def test_an_accepted_attempt_is_recorded_once_with_its_run(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    started = d.start(source_id=d.file())
    [attempt] = d.attempts()
    assert attempt.model_dump(exclude={"attempt_id", "created_at"}) == {
        "tenant_id": "t1",
        "profile": "it_access",
        "source_id": "AR-1",
        "outcome": "accepted",
        "code": None,
        "run_id": started.run_id,
        "acting_user_id": "ivy",
    }
    assert attempt.created_at > T0
    assert d.counts() == [{"outcome": "accepted", "code": "none"}]


def test_a_refused_attempt_is_recorded_once_with_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = Desk(tmp_path, script=[])
    d.file()
    d.refuse_with(monkeypatch, "document_text_too_sparse")
    with pytest.raises(BadRequestError):
        d.start(source_id="AR-1")
    [attempt] = d.attempts()
    assert (attempt.outcome, attempt.code, attempt.run_id, attempt.source_id) == (
        "refused",
        "document_text_too_sparse",
        None,
        "AR-1",
    )
    assert d.counts() == [{"outcome": "refused", "code": "document_text_too_sparse"}]


@pytest.mark.parametrize("code", [BUSY, OUTAGE, "source_unreadable", "source_not_found"])
def test_busy_outage_and_missing_records_are_not_counted_in_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    d = Desk(tmp_path, script=[])
    d.file()
    d.refuse_with(monkeypatch, code)
    with pytest.raises((BadRequestError, TooManyRequestsError)):
        d.start(source_id="AR-1")
    assert d.attempts() == []
    assert d.counts() == [{"outcome": "not_counted", "code": code}]


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"source_id": "../etc/passwd"}, {"source_id": "AR-1", "document": "pasted"}],
)
def test_malformed_starts_are_recorded_nowhere(tmp_path: Path, kwargs: dict[str, Any]) -> None:
    d = Desk(tmp_path, script=[])
    d.file()
    with pytest.raises(BadRequestError):
        d.start(**kwargs)
    with pytest.raises(BadRequestError):
        d.service.start_run(AGENT, objective=" ", profile="it_access", source_id="AR-1")
    with pytest.raises(BadRequestError):
        d.service.start_run(AGENT, objective="x", profile="nope", source_id="AR-1")
    assert d.attempts() == [] and d.counts() == []


def test_another_tenants_attempts_are_never_visible(tmp_path: Path) -> None:
    d = Desk(tmp_path, script=[FINDINGS, PLAN, FINDINGS, PLAN])
    d.start(source_id=d.file())
    d.start(OTHER, source_id=d.file(OTHER, "AR-9"))
    assert [a.source_id for a in d.attempts("t1")] == ["AR-1"]
    assert [a.source_id for a in d.attempts("t2")] == ["AR-9"]


def test_an_unexpected_code_gets_a_bounded_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = Desk(tmp_path, script=[])
    d.file()
    for code in ["AR-1 not found", "x" * 200, "Source_Not_Found"]:
        d.refuse_with(monkeypatch, code)
        with pytest.raises(BadRequestError):
            d.start(source_id="AR-1")
    assert d.counts() == [{"outcome": "not_counted", "code": "other"}] * 3


# --- the record itself --------------------------------------------------------------------------


def attempt(**kw: Any) -> DocumentAttempt:
    base: dict[str, Any] = {
        "attempt_id": "a1",
        "tenant_id": "t1",
        "profile": "contract_review",
        "source_id": "C-1004",
        "outcome": "refused",
        "code": "document_ambiguous",
        "acting_user_id": "ivy",
        "created_at": T0,
    }
    return DocumentAttempt(**{**base, **kw})


@pytest.mark.parametrize(
    "kw",
    [
        {"code": None},
        {"code": "source_unavailable"},
        {"code": "extraction_busy"},
        {"run_id": "r1"},
        {"outcome": "accepted"},
        {"outcome": "accepted", "code": None},  # no run
        {"outcome": "accepted", "code": "document_ambiguous", "run_id": "r1"},
        {"source_id": "../x"},
    ],
)
def test_an_inconsistent_attempt_cannot_be_built(kw: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        attempt(**kw)


def test_the_memory_store_is_write_once_and_filters_by_time() -> None:
    store = InMemoryAttemptStore()
    store.add(attempt(attempt_id="b", created_at=T0 + timedelta(minutes=1)))
    store.add(attempt(attempt_id="a"))
    with pytest.raises(ValueError, match="already exists"):
        store.add(attempt(attempt_id="a"))
    assert [a.attempt_id for a in store.for_tenant("t1")] == ["a", "b"]
    assert [a.attempt_id for a in store.for_tenant("t1", since=T0 + timedelta(seconds=30))] == ["b"]
    assert store.for_tenant("t2") == []


def test_a_reference_without_its_source_is_refused(tmp_path: Path) -> None:
    d = Desk(tmp_path, script=[])
    ref = text_document("tickets", "AR-1", "v", MARKER).ref
    with pytest.raises(ValueError, match="needs the source"):
        d.service._orch.start_run(  # noqa: SLF001 - the engine's own guard
            tenant_id="t1",
            acting_user_id="ivy",
            roles=("it_agent",),
            objective="x",
            profile="it_access",
            document=MARKER,
            document_ref=ref,
        )
