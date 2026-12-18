"""M39 S1: the stores read and write migration 0019's columns, the same in memory and in
Postgres. Nothing in the engine uses them yet; every default keeps today's behaviour."""

from collections.abc import Iterator
from datetime import timedelta

import pytest
from pydantic import ValidationError

from gawe.core.approvals import ApprovalRecord
from gawe.core.runs import InMemoryRunStore, RunStore
from gawe.core.statemachine import RunStatus, StepStatus
from tests.contract.conftest import BOB, Backend
from tests.contract.test_run_store import make_run
from tests.contract.test_store_contracts import T0, H, add_step, approval

# --------------------------------------------------------------------- approvals (D3)


def test_a_steps_requests_are_numbered_in_order(backend: Backend) -> None:
    add_step(backend)
    add_step(backend, "s2")
    first = approval(backend)
    backend.approvals.add(first)
    backend.approvals.record_decision(
        first.approval_id,
        decided_by=BOB,
        decision="rejected",
        comment=None,
        decided_at=T0 + timedelta(minutes=1),
    )
    # A copy of a stored request keeps nothing of its number: the store assigns the next one.
    second = approval(backend, requested_at=T0 + timedelta(minutes=2), request_seq=1)
    backend.approvals.add(second)
    other = approval(backend, "s2")
    backend.approvals.add(other)
    assert [r.request_seq for r in backend.approvals.for_step(backend.run_id, "s1")] == [1, 2]
    assert backend.approvals.get(other.approval_id).request_seq == 1
    assert backend.approvals.get(first.approval_id).voided_at is None


def test_a_request_is_never_added_voided(backend: Backend) -> None:
    add_step(backend)
    voided = approval(
        backend,
        decided_by=BOB,
        decision="approved",
        decided_at=T0 + timedelta(minutes=1),
        voided_at=T0 + timedelta(minutes=2),
        void_reason="approver_lost",
    )
    with pytest.raises(ValueError, match="voided after it is decided"):
        backend.approvals.add(voided)


def test_only_an_approval_is_voided_and_always_with_a_reason() -> None:
    base = {
        "approval_id": "a1",
        "run_id": "r",
        "step_id": "s1",
        "action_hash": H,
        "approver_role": "legal",
        "requested_by": "alice",
        "requested_at": T0,
        "expires_at": T0 + timedelta(hours=1),
        "decided_by": "bob",
        "decided_at": T0 + timedelta(minutes=1),
        "voided_at": T0 + timedelta(minutes=2),
    }
    with pytest.raises(ValidationError, match="only an approval"):
        ApprovalRecord(**base, decision="rejected", void_reason="approver_lost")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="together"):
        ApprovalRecord(**base, decision="approved")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ApprovalRecord(**base, decision="approved", void_reason="because")  # type: ignore[arg-type]
    record = ApprovalRecord(**base, decision="approved", void_reason="ambiguous_order")  # type: ignore[arg-type]
    assert record.void_reason == "ambiguous_order"


# ------------------------------------------------------------------------ steps (D5)


def test_a_steps_generation_round_trips_and_only_increases(backend: Backend) -> None:
    add_step(backend)
    assert backend.steps.get(backend.run_id, "s1").authorization_generation == 0
    raised = backend.steps.transition(
        backend.run_id,
        "s1",
        expected=StepStatus.READY,
        to=StepStatus.POLICY_CHECKED,
        action_hash=H,
        authorization_generation=2,
    )
    assert raised.authorization_generation == 2
    assert backend.steps.get(backend.run_id, "s1") == raised
    with pytest.raises(ValueError, match="only increases"):
        backend.steps.transition(
            backend.run_id,
            "s1",
            expected=StepStatus.POLICY_CHECKED,
            to=StepStatus.FAILED,
            authorization_generation=1,
        )
    assert backend.steps.get(backend.run_id, "s1").status is StepStatus.POLICY_CHECKED


# ------------------------------------------------------------------- attempts (D2)


def test_an_attempts_proof_of_non_dispatch_round_trips(backend: Backend) -> None:
    add_step(backend)
    started = backend.executions.start(backend.run_id, "s1", attempt=1, idempotency_key="k", now=T0)
    assert (started.reached_target, started.retryable) == (None, None)
    closed = backend.executions.finish(
        backend.run_id,
        "s1",
        attempt=1,
        status="failed",
        now=T0 + timedelta(seconds=1),
        error="ToolTransientError",
        reached_target=False,
        retryable=True,
    )
    assert (closed.reached_target, closed.retryable) == (False, True)
    assert backend.executions.attempts(backend.run_id, "s1") == [closed]
    backend.executions.start(backend.run_id, "s1", attempt=2, idempotency_key="k", now=T0)
    unknown = backend.executions.finish(
        backend.run_id, "s1", attempt=2, status="failed", now=T0 + timedelta(seconds=2)
    )
    assert (unknown.reached_target, unknown.retryable) == (None, None)


def test_only_a_failed_attempt_is_retryable(backend: Backend) -> None:
    add_step(backend)
    backend.executions.start(backend.run_id, "s1", attempt=1, idempotency_key="k", now=T0)
    with pytest.raises(ValueError, match="only a failed attempt"):
        backend.executions.finish(
            backend.run_id, "s1", attempt=1, status="succeeded", now=T0, retryable=True
        )
    assert backend.executions.attempts(backend.run_id, "s1")[0].status == "started"


# ------------------------------------------------------------------------- runs (D7)


@pytest.fixture(params=["memory", "postgres"])
def runs(request: pytest.FixtureRequest) -> Iterator[RunStore]:
    if request.param == "memory":
        yield InMemoryRunStore()
        return
    engine = request.getfixturevalue("pg_engine")  # skips when Postgres is not configured
    from gawe.db.run_store import PostgresRunStore

    conn = engine.connect()
    try:
        yield PostgresRunStore(conn)
    finally:
        conn.rollback()
        conn.close()


def test_a_cancel_is_registered_once_and_a_terminal_run_finished_once(runs: RunStore) -> None:
    run = make_run()
    runs.add(run)
    assert runs.get(run.run_id).cancel_requested_at is None
    registered = runs.update(
        run.run_id, cancel_requested_at=T0 + timedelta(seconds=1), cancel_requested_by="alice"
    )
    assert runs.get(run.run_id) == registered
    with pytest.raises(ValueError, match="set once"):
        runs.update(run.run_id, cancel_requested_by="bob")
    with pytest.raises(ValueError, match="only a terminal run"):
        runs.update(run.run_id, finalized_at=T0 + timedelta(seconds=2))
    ended = runs.transition(
        run.run_id,
        expected=RunStatus.CREATED,
        to=RunStatus.CANCELLED,
        completed_at=T0 + timedelta(seconds=2),
    )
    assert ended.finalized_at is None
    finished = runs.update(run.run_id, finalized_at=T0 + timedelta(seconds=3))
    assert runs.get(run.run_id) == finished
    with pytest.raises(ValueError, match="set once"):
        runs.update(run.run_id, finalized_at=T0 + timedelta(seconds=4))


def test_a_run_is_added_live(runs: RunStore) -> None:
    with pytest.raises(ValueError, match="added live"):
        runs.add(make_run(cancel_requested_at=T0, cancel_requested_by="alice"))
    with pytest.raises(ValidationError, match="time and a requester"):
        make_run(cancel_requested_at=T0)


def test_an_approval_is_voided_once_and_reads_back_voided(backend: Backend) -> None:
    from gawe.core.approvals import ApprovalNotVoidableError

    add_step(backend)
    record = approval(backend)
    backend.approvals.add(record)
    with pytest.raises(ApprovalNotVoidableError):
        backend.approvals.void(record.approval_id, reason="approver_lost", voided_at=T0)
    backend.approvals.record_decision(
        record.approval_id,
        decided_by=BOB,
        decision="approved",
        comment=None,
        decided_at=T0 + timedelta(minutes=1),
    )
    at = T0 + timedelta(minutes=2)
    voided = backend.approvals.void(record.approval_id, reason="approver_lost", voided_at=at)
    assert (voided.voided_at, voided.void_reason) == (at, "approver_lost")
    assert backend.approvals.get(record.approval_id) == voided
    again = backend.approvals.void(
        record.approval_id, reason="approver_lost", voided_at=at + timedelta(minutes=1)
    )
    assert again == voided
    with pytest.raises(ApprovalNotVoidableError, match="already voided"):
        backend.approvals.void(record.approval_id, reason="ambiguous_order", voided_at=at)


def test_requests_read_back_in_request_order(backend: Backend) -> None:
    add_step(backend)
    ids = []
    for minute in (0, 0, 0):  # equal times: only the request order tells them apart
        record = approval(backend, requested_at=T0 + timedelta(minutes=minute))
        backend.approvals.add(record)
        backend.approvals.record_decision(
            record.approval_id,
            decided_by=BOB,
            decision="rejected",
            comment=None,
            decided_at=T0 + timedelta(minutes=1),
        )
        ids.append(record.approval_id)
    assert [r.approval_id for r in backend.approvals.for_step(backend.run_id, "s1")] == ids
    assert [r.approval_id for r in backend.approvals.for_run(backend.run_id)] == ids
