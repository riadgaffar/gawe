"""M39 S3: recorded non-dispatch proof, re-admission, owner-only settlement, one identity.

TA-V14 and the plan's S3 cases. A write intent proven never to have reached its target (no
attempt, or every attempt proven unsent with the last retryable) is admitted again through the
executor, sent exactly once, well before the verification deadline. Anything else is read back.
"""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.flow import Crash
from tests.unit.test_write_readback import ALICE, BOB, CRM, MAIL, Env

from gawe.core.approvals import Principal
from gawe.core.canonical import canonical_json, sha256_hex
from gawe.core.executor import ConcurrentExecutionError, RetryPolicy
from gawe.core.expiry import expiry_job
from gawe.core.maintenance import JobConflictError
from gawe.core.readback import generation_payload, operation_identity
from gawe.core.refusals import REFUSAL_CODES
from gawe.core.statemachine import RunStatus, StepStatus
from gawe.core.undo import reversal_key, undo_identity
from gawe.core.verification import READMIT, VerificationResolver
from gawe.maintenance.readback import ReadbackJobs
from gawe.maintenance.runner import OUTCOMES, MaintenanceRunner

# A read tool under the step id the helpers use.
READ = {
    "id": "write",
    "tool": "clm.get_contract",
    "args": {"contract_id": "C-1001"},
    "depends_on": [],
}


def resolver(e: Env) -> VerificationResolver:
    r = e.orch._executor.verification
    assert r is not None
    return r


def attempts(e: Env) -> list[Any]:
    return e.stores.executions.attempts(e.run_id, "write")


def step(e: Env) -> Any:
    return e.stores.steps.get(e.run_id, "write")


def crash_in_backoff(e: Env, monkeypatch: pytest.MonkeyPatch, target: Any) -> None:
    """One retryable pre-dispatch rejection, then the worker dies in its retry backoff."""
    target.faults.fail_next()

    def die(_: float) -> None:
        raise Crash()

    monkeypatch.setattr(e.orch._executor, "_sleep", die)
    with pytest.raises(Crash):
        e.execute()
    monkeypatch.undo()


def crash_after_close(e: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker dies just after an attempt is closed as failed (its audit is next)."""
    audit = e.orch._executor._audit
    original = audit.record

    def record(*args: Any, **kwargs: Any) -> Any:
        value = original(*args, **kwargs)
        if args[1] == "execution.attempt_failed":
            raise Crash()
        return value

    monkeypatch.setattr(audit, "record", record)
    with pytest.raises(Crash):
        e.execute()
    monkeypatch.undo()


def crash_after_intent(e: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = resolver(e).jobs
    original = jobs.add

    def add(*args: Any, **kwargs: Any) -> Any:
        value = original(*args, **kwargs)
        if args[0].kind == "write_readback":
            raise Crash()
        return value

    monkeypatch.setattr(jobs, "add", add)
    with pytest.raises(Crash):
        e.execute()
    monkeypatch.undo()


def tick(e: Env, continue_run: Any = None) -> dict[str, int]:
    runner = MaintenanceRunner(
        store=e.stores.maintenance,
        handlers=[ReadbackJobs(resolver(e), continue_run or e.orch.advance)],
        clock=e.clock,
    )
    (beat,) = [b for b in runner.tick() if b.kind == "write_readback"]
    return dict(beat.outcomes)


# -- TA-V14: four failure kinds --------------------------------------------------------------


@pytest.mark.parametrize("path", ["advance", "maintenance"])
def test_retryable_rejection_is_readmitted_and_sent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    e = Env(tmp_path)
    crash_in_backoff(e, monkeypatch, e.clm)
    (first,) = attempts(e)
    assert (first.status, first.reached_target, first.retryable) == ("failed", False, True)
    assert e.job.result is None and len(e.target.records()) == 0
    e.clock.advance(seconds=31)
    if path == "advance":
        assert e.advance() is RunStatus.COMPLETED
    else:
        assert tick(e)["readmitted"] == 1
        assert e.stores.runs.get(e.run_id).status is RunStatus.COMPLETED
    assert len(e.target.records()) == 1 and len(e.calls) == 2
    assert e.job.result["outcome"] == "agreement" and e.job.continued
    # Well before the verification deadline, and under the same operation key.
    assert e.clock.now < e.job.deadline
    assert {a.idempotency_key for a in attempts(e)} == {e.job.operation_key}
    assert [a.attempt for a in attempts(e)] == [1, 2]
    events = e.stores.audit.events(e.run_id)
    assert [x.type for x in events].count("execution.readmitted") == 1


def test_permanent_rejection_is_settled_before_its_attempt_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    e.clm.faults.fail_next(transient=False)
    crash_after_close(e, monkeypatch)
    (first,) = attempts(e)
    assert (first.status, first.reached_target, first.retryable) == ("failed", False, False)
    assert e.job.result is not None and e.job.result["outcome"] == "not_dispatched"
    e.clock.advance(seconds=31)
    e.advance()
    assert step(e).status is StepStatus.FAILED
    assert len(e.calls) == 1 and e.target.records() == []


def test_failure_after_acceptance_only_reconciles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    accept = e.target.accept

    def accepted_then_lost(*args: Any, **kwargs: Any) -> Any:
        accept(*args, **kwargs)
        raise RuntimeError("connection reset")

    monkeypatch.setattr(e.target, "accept", accepted_then_lost)
    crash_after_close(e, monkeypatch)
    (first,) = attempts(e)
    assert (first.status, first.reached_target, first.retryable) == ("failed", None, False)
    assert not resolver(e).readmissible(step(e), e.job)
    e.clock.advance(seconds=31)
    assert e.advance() is RunStatus.COMPLETED
    assert len(e.calls) == 1 and len(e.target.records()) == 1


def test_refusal_evidence_settles_and_is_never_readmitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    crash_in_backoff(e, monkeypatch, e.clm)
    code = sorted(REFUSAL_CODES)[0]
    r = resolver(e)
    r.change(e.job, evidence={"refusal": {"code": code, "observations": []}})
    assert not r.readmissible(step(e), e.job)
    e.clock.advance(seconds=31)
    e.advance()
    assert e.job.result == {"outcome": "not_dispatched", "code": code}
    assert step(e).status is StepStatus.FAILED
    assert len(e.calls) == 1 and e.target.records() == []


# -- TA-V14: the limits on re-admission ------------------------------------------------------


def test_readmission_past_the_retry_budget_settles_unsent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    crash_in_backoff(e, monkeypatch, e.clm)
    e.orch._executor._retry = RetryPolicy(max_attempts=1)
    e.clock.advance(seconds=31)
    e.advance()
    assert e.job.result == {"outcome": "not_dispatched", "code": "retries_exhausted"}
    assert step(e).status is StepStatus.FAILED and len(e.calls) == 1


def test_readmission_past_the_dispatch_deadline_settles_unsent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    crash_in_backoff(e, monkeypatch, e.clm)
    e.clock.advance(minutes=6)
    e.advance()
    assert e.job.result == {"outcome": "not_dispatched", "code": "dispatch_deadline"}
    assert step(e).status is StepStatus.FAILED
    assert len(e.calls) == 1 and e.target.records() == []


def test_readmission_after_the_approval_expired_settles_unsent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path, "mail", args={**MAIL, "to": "vendor@outside.example"})
    e.advance()
    (request,) = e.service.inbox(BOB)
    # Approved a minute before the request expires; the first attempt fails retryably.
    e.clock.now = request.expires_at - timedelta(seconds=60)
    e.mail.faults.fail_next()

    def die(_: float) -> None:
        raise Crash()

    monkeypatch.setattr(e.orch._executor, "_sleep", die)
    with pytest.raises(Crash):
        e.service._approvals.decide(
            request.approval_id,
            decider=Principal(BOB.user_id, BOB.roles),
            decision="approved",
            action_hash=request.action_hash,
        )
        e.advance()
    monkeypatch.undo()
    assert len(attempts(e)) == 1 and e.job.result is None
    e.clock.advance(seconds=61)  # past the approval's expiry, before the dispatch deadline
    assert e.clock.now < e.job.deadline
    e.advance()
    assert e.job.result == {"outcome": "not_dispatched", "code": "approval_missing"}
    assert len(e.calls) == 1 and e.target.records() == []


def test_readmission_without_the_lease_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    crash_in_backoff(e, monkeypatch, e.clm)
    e.clock.advance(seconds=10)  # the crashed worker's intent lease still holds
    before = e.job
    with pytest.raises(ConcurrentExecutionError):
        e.orch._executor.readmit(step(e))
    assert e.job == before and len(attempts(e)) == 1 and len(e.calls) == 1


# -- the deployment changed while the intent waited ------------------------------------------


@pytest.mark.parametrize("change", ["prepare_only", "retired"])
@pytest.mark.parametrize("path", ["advance", "maintenance"])
def test_a_deployment_change_refuses_the_readmission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, path: str
) -> None:
    e = Env(tmp_path)
    crash_after_intent(e, monkeypatch)
    assert attempts(e) == [] and e.job.result is None
    current = step(e)
    executor = e.orch._executor
    if change == "prepare_only":  # the restart reserves the tool for a person (M20)
        executor._prepare_only = frozenset({(current.tool, current.tool_version)})
        expected = "prepare_only"
    else:
        registry = executor._registry
        original = registry.get

        def retired(tool: str, version: str | None = None) -> Any:
            manifest = original(tool, version)
            if tool == current.tool:
                return manifest.model_copy(update={"retired": True})
            return manifest

        monkeypatch.setattr(registry, "get", retired)
        expected = "unsupported_tool_version"
    e.clock.advance(seconds=31)
    if path == "advance":
        e.advance()
    else:
        tick(e)
    assert e.job.result == {"outcome": "not_dispatched", "code": expected}
    assert step(e).status is StepStatus.FAILED
    assert e.calls == [] and e.target.records() == []


# -- the read-back handler hands the intent back ---------------------------------------------


def test_handler_releases_the_intent_and_a_delayed_continuation_sends_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "readmitted" in OUTCOMES
    e = Env(tmp_path)
    crash_in_backoff(e, monkeypatch, e.clm)
    e.clock.advance(seconds=31)
    pending: list[str] = []
    assert tick(e, pending.append)["readmitted"] == 1
    assert pending == [e.run_id]
    released = e.job
    assert released.lease_owner is None and released.result is None
    assert released.due_at == e.clock.now + timedelta(seconds=30)
    # Not picked up again in the same interval.
    assert tick(e, pending.append).get("readmitted", 0) == 0 and pending == [e.run_id]
    # The background pool gets to the run later; it is still sent exactly once.
    e.clock.advance(seconds=5)
    assert e.orch.advance(e.run_id).status is RunStatus.COMPLETED
    assert e.orch.advance(e.run_id).status is RunStatus.COMPLETED
    assert len(e.calls) == 2 and len(e.target.records()) == 1


def test_resolver_returns_readmit_without_reading_or_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    crash_in_backoff(e, monkeypatch, e.clm)
    e.clock.advance(seconds=31)
    r = resolver(e)
    reads: list[Any] = []
    key = (step(e).tool, step(e).tool_version)
    monkeypatch.setitem(r.adapters, key, lambda *a: reads.append(a))
    before = e.job
    assert r.resolve(step(e)) == READMIT
    assert reads == [] and e.job == before


# -- hash drift settles directly, identity checks unchanged ----------------------------------


def test_hash_drift_fails_the_step_and_continues_the_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    crash_in_backoff(e, monkeypatch, e.clm)
    drifted = step(e).model_copy(update={"resolved_args": {**CRM, "summary": "rewritten"}})
    e.stores.steps._steps[(e.run_id, "write")] = drifted  # noqa: SLF001
    e.clock.advance(seconds=31)
    e.advance()
    assert step(e).status is StepStatus.FAILED and step(e).error == "stored_hash_drift"
    assert e.job.result == {"outcome": "not_dispatched", "code": "stored_hash_drift"}
    assert e.job.continued and e.job.evidence_seq is not None
    assert len(e.calls) == 1 and e.target.records() == []
    with pytest.raises(JobConflictError, match="identity"):
        resolver(e)._validate_identity(step(e), e.job)


# -- closing paths record their proof --------------------------------------------------------


def test_a_started_write_attempt_closed_by_the_resolver_proves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    start = e.stores.executions.start

    def started_then_died(*args: Any, **kwargs: Any) -> Any:
        start(*args, **kwargs)
        raise Crash()

    monkeypatch.setattr(e.stores.executions, "start", started_then_died)
    with pytest.raises(Crash):
        e.execute()
    monkeypatch.undo()
    assert not resolver(e).readmissible(step(e), e.job)
    e.clock.advance(minutes=6)
    assert e.advance() is RunStatus.UNKNOWN
    (first,) = attempts(e)
    assert (first.status, first.reached_target, first.retryable) == ("failed", None, False)
    assert len(e.calls) == 0


def test_step_takeover_of_a_started_attempt_records_no_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path, steps=[READ])
    start = e.stores.executions.start

    def started_then_died(*args: Any, **kwargs: Any) -> Any:
        start(*args, **kwargs)
        raise Crash()

    monkeypatch.setattr(e.stores.executions, "start", started_then_died)
    with pytest.raises(Crash):
        e.execute()
    monkeypatch.undo()
    e.clock.advance(minutes=6)
    assert e.advance() is RunStatus.COMPLETED
    first, second = attempts(e)
    assert (first.status, first.error) == ("failed", "lease_expired")
    assert first.reached_target is None and first.retryable is None
    assert second.status == "succeeded"


def test_resolver_closes_an_attempt_with_the_intents_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal recorded, then a crash before its attempt closed: the resolver closes it."""
    e = Env(tmp_path)
    crash_in_backoff(e, monkeypatch, e.clm)
    r = resolver(e)
    code = sorted(REFUSAL_CODES)[0]
    e.stores.executions.start(
        e.run_id, "write", attempt=2, idempotency_key=e.job.operation_key, now=e.clock.now
    )
    r.change(e.job, evidence={"refusal": {"code": code, "observations": []}})
    e.clock.advance(seconds=31)
    e.advance()
    second = attempts(e)[1]
    assert (second.status, second.reached_target, second.retryable) == ("failed", False, False)


def test_read_tool_attempts_record_retryability(tmp_path: Path) -> None:
    e = Env(tmp_path, steps=[READ])
    e.clm.faults.fail_next()
    assert e.execute() is RunStatus.COMPLETED
    first, second = attempts(e)
    assert (first.status, first.reached_target, first.retryable) == ("failed", False, True)
    assert (second.status, second.reached_target, second.retryable) == ("succeeded", None, None)


# -- only the owner settles ------------------------------------------------------------------


def test_only_the_owner_settles_an_intent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    e = Env(tmp_path)
    crash_in_backoff(e, monkeypatch, e.clm)
    stale = e.job
    r = resolver(e)
    e.clock.advance(seconds=31)
    taken = r.change(stale, lease_owner="another", lease_until=e.clock.now + timedelta(seconds=30))
    with pytest.raises(ConcurrentExecutionError):
        e.orch._executor._settle(stale, result={"outcome": "not_dispatched", "code": "x"})
    assert e.job == taken and e.job.result is None
    with pytest.raises(ConcurrentExecutionError):
        e.orch._executor.readmit(step(e))
    assert e.job == taken and len(e.calls) == 1


# -- one operation identity ------------------------------------------------------------------


def test_generation_zero_keeps_every_identity_byte_for_byte(tmp_path: Path) -> None:
    h, v = "a" * 64, 3

    def legacy(body: dict[str, Any]) -> str:
        return sha256_hex(canonical_json(body))

    key = legacy({"domain": "gawe.write_operation.v1", "action_hash": h, "plan_version": v})
    assert operation_identity(h, v) == operation_identity(h, v, 0) == key
    undo = legacy(
        {
            "domain": "gawe.undo_record.v1",
            "tenant_id": "t1",
            "run_id": "r",
            "step_id": "s",
            "action_hash": h,
        }
    )
    assert undo_identity("t1", "r", "s", h) == undo_identity("t1", "r", "s", h, 0) == undo
    rev = legacy({"domain": "gawe.undo.v1", "operation_key": key})
    assert reversal_key(key) == reversal_key(key, 0) == rev
    assert generation_payload("t", "1", 0) == {"tool": "t", "version": "1"}
    # Above 0, every component changes.
    assert operation_identity(h, v, 1) != key
    assert undo_identity("t1", "r", "s", h, 1) != undo
    assert reversal_key(key, 1) != rev
    assert generation_payload("t", "1", 1) == {"tool": "t", "version": "1", "generation": 1}
    # Grant expiry uses the step's generation's key.
    e = Env(tmp_path, "iam")
    assert e.execute() is RunStatus.COMPLETED
    s, run = step(e), e.stores.runs.get(e.run_id)
    assert s.action_hash is not None
    assert expiry_job(s, run, e.clock.now).payload["grant_key"] == operation_identity(
        s.action_hash, run.plan_version
    )
    later = s.model_copy(update={"authorization_generation": 1})
    assert expiry_job(later, run, e.clock.now).payload["grant_key"] == operation_identity(
        s.action_hash, run.plan_version, 1
    )


def test_an_earlier_generations_settled_intent_gets_its_audit_once(tmp_path: Path) -> None:
    """A crash between the step's transition and the audit (D5): recovery records the event
    once, without touching the step, then marks the intent continued."""
    e = Env(tmp_path)
    e.target.visible_at = e.clock.now + timedelta(seconds=60)
    e.execute()
    r = resolver(e)
    old = r.change(
        e.job, result={"outcome": "not_dispatched", "code": "approver_lost"}, evidence_seq=None
    )
    assert old.evidence_seq is None
    ready = step(e).model_copy(
        update={"status": StepStatus.READY, "authorization_generation": 1, "error": None}
    )
    e.stores.steps._steps[(e.run_id, "write")] = ready  # noqa: SLF001
    r.acknowledge(e.run_id)
    r.acknowledge(e.run_id)
    job = e.stores.maintenance.get(ALICE.tenant_id, old.job_id)
    assert job is not None and job.continued and job.evidence_seq is not None
    payload = {
        "step_id": "write",
        "operation_key": old.operation_key,
        "evidence_hash": sha256_hex(canonical_json(old.evidence)),
        "status": "ready",  # since S4, approver_lost sends the step back to READY
        "code": "approver_lost",
    }
    events = [
        x
        for x in e.stores.audit.events(e.run_id)
        if x.payload_hash == sha256_hex(canonical_json(payload))
    ]
    assert [x.seq for x in events] == [job.evidence_seq]
    assert step(e) == ready
