"""Behavior every StepStore / ApprovalStore / ExecutionStore implementation must share."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from gawe.core.approvals import (
    SYSTEM_ACTOR,
    ApprovalAlreadyDecidedError,
    ApprovalAlreadyOpenError,
    ApprovalNotFoundError,
    ApprovalRecord,
)
from gawe.core.models import DecisionCheck
from gawe.core.records import (
    AttemptConflictError,
    StaleStateError,
    StepNotFoundError,
    StepRecord,
)
from gawe.core.statemachine import IllegalTransitionError, StepStatus
from tests.contract.conftest import ALICE, BOB, Backend, create_run
from tests.helpers import DIGEST, signer

H = "a" * 64
H2 = "b" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def add_step(b: Backend, step_id: str = "s1", **kw: object) -> StepRecord:
    fields: dict[str, object] = {
        "run_id": b.run_id,
        "step_id": step_id,
        "tool": "contracts.send_email",
        "tool_version": "1.0.0",
        "status": StepStatus.READY,
    }
    record = StepRecord(**{**fields, **kw})  # type: ignore[arg-type]
    b.steps.add(record)
    return record


def approval(b: Backend, step_id: str = "s1", **kw: object) -> ApprovalRecord:
    fields: dict[str, object] = {
        "approval_id": str(uuid.uuid4()),
        "run_id": b.run_id,
        "step_id": step_id,
        "action_hash": H,
        "approver_role": "legal_reviewer",
        "requested_by": ALICE,
        "requested_at": T0,
        "expires_at": T0 + timedelta(hours=1),
    }
    return ApprovalRecord(**{**fields, **kw})  # type: ignore[arg-type]


# ----------------------------------------------------------------------------- steps


def test_step_round_trips_every_field(backend: Backend) -> None:
    record = add_step(
        backend,
        args_template={"to": {"$ref": "s0.output.address"}, "body": "hi"},
        depends_on=("s0",),
        preparation={"recipient_lookup_at": T0.isoformat()},
        policy_decision=signer().seal(
            policy_digest=DIGEST,
            step_id="s1",
            action_hash=H,
            outcome="allow",
            rule_ids=["test"],
            reason="allowed",
            checks=[
                DecisionCheck(rule_id="test", path="to", op="domain_in", unreadable=False),
                DecisionCheck(rule_id="test", path="body", op="exists", unreadable=False),
            ],
        ),
        resolved_args={"to": "a@b.com", "body": "hi"},
    )
    assert backend.steps.get(backend.run_id, "s1") == record


def test_duplicate_step_is_rejected(backend: Backend) -> None:
    add_step(backend)
    with pytest.raises(ValueError, match="already exists"):
        add_step(backend)


def test_unknown_step(backend: Backend) -> None:
    with pytest.raises(StepNotFoundError):
        backend.steps.get(backend.run_id, "nope")
    with pytest.raises(StepNotFoundError):
        backend.steps.transition(
            backend.run_id, "nope", expected=StepStatus.READY, to=StepStatus.POLICY_CHECKED
        )


def test_transition_persists_changes(backend: Backend) -> None:
    add_step(backend, resolved_args={"to": "a@b.com"})
    changed = backend.steps.transition(
        backend.run_id,
        "s1",
        expected=StepStatus.READY,
        to=StepStatus.POLICY_CHECKED,
        action_hash=H,
    )
    stored = backend.steps.get(backend.run_id, "s1")
    assert stored == changed
    assert (stored.status, stored.action_hash) == (StepStatus.POLICY_CHECKED, H)


def test_transition_is_compare_and_set(backend: Backend) -> None:
    add_step(backend)
    backend.steps.transition(
        backend.run_id, "s1", expected=StepStatus.READY, to=StepStatus.POLICY_CHECKED, action_hash=H
    )
    with pytest.raises(StaleStateError):
        backend.steps.transition(
            backend.run_id, "s1", expected=StepStatus.READY, to=StepStatus.FAILED
        )
    assert backend.steps.get(backend.run_id, "s1").status is StepStatus.POLICY_CHECKED


def test_transition_rejects_illegal_unknown_and_hashless(backend: Backend) -> None:
    add_step(backend)
    with pytest.raises(IllegalTransitionError):
        backend.steps.transition(
            backend.run_id, "s1", expected=StepStatus.READY, to=StepStatus.EXECUTING
        )
    with pytest.raises(ValueError, match="cannot update"):
        backend.steps.transition(
            backend.run_id, "s1", expected=StepStatus.READY, to=StepStatus.FAILED, tool="other"
        )
    with pytest.raises(ValidationError):  # past policy requires the action hash
        backend.steps.transition(
            backend.run_id, "s1", expected=StepStatus.READY, to=StepStatus.POLICY_CHECKED
        )
    assert backend.steps.get(backend.run_id, "s1").status is StepStatus.READY


def test_failure_records_a_short_error(backend: Backend) -> None:
    add_step(backend)
    backend.steps.transition(
        backend.run_id, "s1", expected=StepStatus.READY, to=StepStatus.FAILED, error="boom"
    )
    stored = backend.steps.get(backend.run_id, "s1")
    assert (stored.status, stored.error) == (StepStatus.FAILED, "boom")


# -------------------------------------------------------------------------- approvals


def test_approval_round_trips_and_is_listed(backend: Backend) -> None:
    add_step(backend)
    record = approval(
        backend,
        preparation={"recipient_lookup_at": T0.isoformat()},
        resolved_args={"delivery": {"mailboxes": ["a@b.example"]}},
    )
    backend.approvals.add(record)
    stored = record.model_copy(update={"request_seq": 1})  # M39: the store numbers requests
    assert backend.approvals.get(record.approval_id) == stored
    assert backend.approvals.for_step(backend.run_id, "s1") == [stored]
    assert stored in backend.approvals.open_approvals()
    assert backend.approvals.for_step(backend.run_id, "other") == []


def test_only_one_open_approval_per_step(backend: Backend) -> None:
    add_step(backend)
    backend.approvals.add(approval(backend))
    with pytest.raises(ApprovalAlreadyOpenError):
        backend.approvals.add(approval(backend))


def test_decision_is_recorded_once(backend: Backend) -> None:
    add_step(backend)
    record = approval(backend)
    backend.approvals.add(record)
    decided = backend.approvals.record_decision(
        record.approval_id,
        decided_by=BOB,
        decision="approved",
        comment="ok",
        decided_at=T0 + timedelta(minutes=5),
    )
    assert backend.approvals.get(record.approval_id) == decided
    assert (decided.decision, decided.decided_by, decided.comment) == ("approved", BOB, "ok")
    assert record.approval_id not in [r.approval_id for r in backend.approvals.open_approvals()]
    with pytest.raises(ApprovalAlreadyDecidedError):
        backend.approvals.record_decision(
            record.approval_id, decided_by=BOB, decision="rejected", comment=None, decided_at=T0
        )


def test_the_system_closes_an_approval_by_rejecting_it(backend: Backend) -> None:
    # `close_for_run`'s write: a rejection with the system as decider. On Postgres that has no
    # user (0018); it reads back the same as in memory, and like any decision it is final.
    add_step(backend)
    record = approval(backend)
    backend.approvals.add(record)
    closed = backend.approvals.record_system_closure(
        record.approval_id, reason="run_cancelled", decided_at=T0 + timedelta(minutes=5)
    )
    assert backend.approvals.get(record.approval_id) == closed
    assert (closed.decision, closed.decided_by, closed.comment) == (
        "rejected",
        SYSTEM_ACTOR,
        "run_cancelled",
    )
    with pytest.raises(ApprovalAlreadyDecidedError):
        backend.approvals.record_decision(
            record.approval_id, decided_by=BOB, decision="approved", comment=None, decided_at=T0
        )


def test_a_decided_approval_frees_the_step_for_a_new_request(backend: Backend) -> None:
    add_step(backend)
    first = approval(backend)
    backend.approvals.add(first)
    backend.approvals.record_decision(
        first.approval_id,
        decided_by=BOB,
        decision="rejected",
        comment=None,
        decided_at=T0 + timedelta(minutes=1),
    )
    backend.approvals.add(approval(backend))
    assert len(backend.approvals.for_step(backend.run_id, "s1")) == 2


def _decide(b: Backend, record: ApprovalRecord, decision: str, minutes: int) -> None:
    b.approvals.record_decision(
        record.approval_id,
        decided_by=BOB,
        decision=decision,  # type: ignore[arg-type]
        comment=f"{decision} at {minutes}",
        decided_at=T0 + timedelta(minutes=minutes),
    )


def test_for_run_returns_what_for_step_returns_for_every_step(backend: Backend) -> None:
    # M34: the run view reads a run's approvals at once; it must see what each step sees.
    for sid in ("s2", "s1", "s3"):
        add_step(backend, sid)
    first = approval(backend, "s1")
    backend.approvals.add(first)
    _decide(backend, first, "rejected", 1)
    again = approval(backend, "s1", requested_at=T0 + timedelta(minutes=2))
    backend.approvals.add(again)
    only = approval(backend, "s2", action_hash=H2)
    backend.approvals.add(only)
    _decide(backend, only, "approved", 3)
    # Another run's approval stays out.
    other_run = create_run(backend.conn) if backend.conn is not None else str(uuid.uuid4())
    add_step(Backend(backend.name, backend.steps, backend.approvals, backend.executions, other_run))
    backend.approvals.add(approval(backend, "s1", run_id=other_run))

    found = backend.approvals.for_run(backend.run_id)
    assert [(r.step_id, r.requested_at) for r in found] == sorted(
        (r.step_id, r.requested_at) for r in found
    )
    for sid in ("s1", "s2", "s3"):
        assert [r for r in found if r.step_id == sid] == backend.approvals.for_step(
            backend.run_id, sid
        )
    expected = [first.approval_id, again.approval_id, only.approval_id]
    assert [r.approval_id for r in found] == expected


def test_for_run_of_an_unknown_run_is_empty(backend: Backend) -> None:
    assert backend.approvals.for_run(str(uuid.uuid4())) == []
    assert backend.approvals.for_run("not-a-run") == []


def test_an_older_plans_approvals_never_show(backend: Backend) -> None:
    # The engine never re-plans today; Postgres's current-plan join keeps an older plan's
    # approvals out if a run ever gets a second plan, even under a reused step id.
    if backend.conn is None:
        pytest.skip("only Postgres keeps plan versions; the memory store has none")
    from sqlalchemy import text

    add_step(backend, "s1")
    old = approval(backend, "s1")
    backend.approvals.add(old)
    _decide(backend, old, "approved", 1)
    backend.conn.execute(
        text(
            "INSERT INTO plans (run_id, version, steps, planner_model) "
            "VALUES (CAST(:r AS uuid), 2, '[]', 'fake')"
        ),
        {"r": backend.run_id},
    )
    backend.conn.execute(
        text("UPDATE runs SET current_plan_version = 2 WHERE id = CAST(:r AS uuid)"),
        {"r": backend.run_id},
    )
    assert backend.approvals.for_run(backend.run_id) == []
    assert backend.approvals.for_step(backend.run_id, "s1") == []
    add_step(backend, "s1")
    new = approval(backend, "s1", requested_at=T0 + timedelta(minutes=5))
    backend.approvals.add(new)
    # M39: the new plan's step is a new row, so its first request is numbered 1 again.
    stored = new.model_copy(update={"request_seq": 1})
    assert backend.approvals.for_run(backend.run_id) == [stored]
    assert backend.approvals.for_step(backend.run_id, "s1") == [stored]


def test_unknown_approval_ids(backend: Backend) -> None:
    for bad in ("nope", str(uuid.uuid4())):
        with pytest.raises(ApprovalNotFoundError):
            backend.approvals.get(bad)
        with pytest.raises(ApprovalNotFoundError):
            backend.approvals.record_decision(
                bad, decided_by=BOB, decision="approved", comment=None, decided_at=T0
            )


def test_requester_cannot_decide_their_own_approval(backend: Backend) -> None:
    add_step(backend)
    record = approval(backend)
    backend.approvals.add(record)
    with pytest.raises(ValidationError):
        backend.approvals.record_decision(
            record.approval_id, decided_by=ALICE, decision="approved", comment=None, decided_at=T0
        )
    assert backend.approvals.get(record.approval_id).is_open


# -------------------------------------------------------------------------- executions


def test_attempts_are_numbered_in_sequence(backend: Backend) -> None:
    add_step(backend)
    b = backend
    b.executions.start(b.run_id, "s1", attempt=1, idempotency_key="k", now=T0)
    for bad in (1, 3, 0):
        with pytest.raises(AttemptConflictError):
            b.executions.start(b.run_id, "s1", attempt=bad, idempotency_key="k", now=T0)
    b.executions.finish(b.run_id, "s1", attempt=1, status="failed", now=T0, error="boom")
    b.executions.start(b.run_id, "s1", attempt=2, idempotency_key="k", now=T0)
    history = b.executions.attempts(b.run_id, "s1")
    assert [(a.attempt, a.status) for a in history] == [(1, "failed"), (2, "started")]
    assert history[0].error == "boom" and history[0].finished_at == T0


def test_an_attempt_finishes_exactly_once(backend: Backend) -> None:
    add_step(backend)
    b = backend
    b.executions.start(b.run_id, "s1", attempt=1, idempotency_key="k", now=T0)
    done = b.executions.finish(b.run_id, "s1", attempt=1, status="succeeded", now=T0, output_hash=H)
    assert b.executions.attempts(b.run_id, "s1") == [done]
    assert (done.idempotency_key, done.output_hash) == ("k", H)
    with pytest.raises(AttemptConflictError):
        b.executions.finish(b.run_id, "s1", attempt=1, status="failed", now=T0)
    with pytest.raises(AttemptConflictError):
        b.executions.finish(b.run_id, "s1", attempt=7, status="failed", now=T0)


def test_output_is_write_once_and_round_trips(backend: Backend) -> None:
    add_step(backend)
    b = backend
    assert b.executions.load_output(b.run_id, "s1") is None
    first = {"message_id": "m1", "nested": {"n": [1, 2, {"x": None}]}, "ok": True}
    b.executions.save_output(b.run_id, "s1", first)
    b.executions.save_output(b.run_id, "s1", {"message_id": "OTHER"})
    assert b.executions.load_output(b.run_id, "s1") == first


def test_attempts_for_a_step_without_history_is_empty(backend: Backend) -> None:
    add_step(backend)
    assert backend.executions.attempts(backend.run_id, "s1") == []


def test_stale_action_cannot_claim_refreshed_step(backend: Backend) -> None:
    add_step(backend, status=StepStatus.POLICY_CHECKED, action_hash=H2)
    with pytest.raises(StaleStateError):
        backend.steps.transition(
            backend.run_id,
            "s1",
            expected=StepStatus.POLICY_CHECKED,
            to=StepStatus.EXECUTING,
            expected_action_hash=H,
        )
    assert backend.steps.get(backend.run_id, "s1").action_hash == H2


def test_unset_hash_cas_cannot_overwrite_refresh(backend: Backend) -> None:
    add_step(backend, action_hash=H, preparation={"reapproval_required": True})
    with pytest.raises(StaleStateError):
        backend.steps.transition(
            backend.run_id,
            "s1",
            expected=StepStatus.READY,
            to=StepStatus.POLICY_CHECKED,
            expected_action_hash=None,
            action_hash=H2,
            preparation={"reapproval_required": False},
        )
    assert backend.steps.get(backend.run_id, "s1").preparation["reapproval_required"] is True


def test_a_hand_off_round_trips_through_its_states(backend: Backend) -> None:
    # M20: a prepare-only step is prepared, then a person marks it.
    from gawe.core.records import Handoff

    add_step(backend, resolved_args={"to": "a@b.com"})
    backend.steps.transition(
        backend.run_id, "s1", expected=StepStatus.READY, to=StepStatus.POLICY_CHECKED, action_hash=H
    )
    prepared = backend.steps.transition(
        backend.run_id,
        "s1",
        expected=StepStatus.POLICY_CHECKED,
        to=StepStatus.PREPARED,
        handoff=Handoff(role="legal_reviewer"),
    )
    assert backend.steps.get(backend.run_id, "s1") == prepared
    done = backend.steps.transition(
        backend.run_id,
        "s1",
        expected=StepStatus.PREPARED,
        to=StepStatus.DONE_BY_PERSON,
        expected_action_hash=H,
        handoff=Handoff(role="legal_reviewer", by=BOB, at=T0, reference="ENV-1"),
    )
    stored = backend.steps.get(backend.run_id, "s1")
    assert stored == done and stored.handoff is not None
    assert (stored.handoff.by, stored.handoff.reference) == (BOB, "ENV-1")
    with pytest.raises(IllegalTransitionError):
        backend.steps.transition(
            backend.run_id, "s1", expected=StepStatus.DONE_BY_PERSON, to=StepStatus.EXECUTING
        )


def test_steps_are_listed_by_tool_version(backend: Backend) -> None:
    # M21: finding grants made before M16b. Only the named version, ordered by step.
    add_step(backend, "s2", tool="iam.grant_access", tool_version="1.0.0")
    add_step(backend, "s1", tool="iam.grant_access", tool_version="1.0.0")
    add_step(backend, "s3", tool="iam.grant_access", tool_version="2.0.0")
    add_step(backend, "s4")
    listed = backend.steps.list_for_tool("iam.grant_access", "1.0.0")
    assert [s.step_id for s in listed] == ["s1", "s2"]
    assert listed[0] == backend.steps.get(backend.run_id, "s1")
    assert backend.steps.list_for_tool("iam.grant_access", "9.9.9") == []
