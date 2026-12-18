"""M39 S7: finishing a run (D7). Approvals closed before the terminal status; the completion
hook split into required and best-effort parts, with `finalized_at` set after the required one;
lost closure events replayed; the `run_finish` sweep and startup recovery; a step left executing
taken over by the lease rule; an undo cancelled while its restore is read back. TA-V12, V13,
V16's second half and V19."""

import threading
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.engine_flow import EMAIL_PLAN, INTERNAL_PLAN, EngineFlow
from tests.flow import T0, Clock, Crash
from tests.helpers import signer
from tests.unit.test_m39_cancel import READ_THEN_WRITE, states, wrap_tool
from tests.unit.test_write_readback import ALICE, BOB, Env

from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.errors import ConflictError
from gawe.api.settings_runs import SettingsChanges
from gawe.api.wiring import assemble, memory_stores
from gawe.apps import contract_review as cr
from gawe.core.audit import AuditLog
from gawe.core.canonical import canonical_json, sha256_hex
from gawe.core.executor import ToolTransientError
from gawe.core.maintenance import InMemoryMaintenanceStore, MaintenanceJob
from gawe.core.runs import InMemoryRunStore, RunRecord
from gawe.core.statemachine import RunStatus, StepStatus
from gawe.engine.recovery import resume_interrupted
from gawe.llm.fake import FakeProvider
from gawe.maintenance.run_finish import (
    LIFETIME,
    RunFinishJobs,
    run_finish_id,
    run_finish_job,
)
from gawe.maintenance.runner import MaintenanceRunner, assess

WAIT = 5.0
INTERVAL = timedelta(seconds=30)


def types(f: EngineFlow, run_id: str = "run1") -> list[str]:
    return [e.type for e in f.audit.events(run_id)]


def env_types(e: Env, run_id: str | None = None) -> list[str]:
    return [x.type for x in e.stores.audit.events(run_id or e.run_id)]


def tick(e: Env, seconds: float = 30) -> None:
    e.clock.advance(seconds=seconds)
    runner = e.service.maintenance_runner
    assert runner is not None
    runner.tick()


def finish_job(e: Env, run_id: str | None = None) -> MaintenanceJob | None:
    return e.stores.maintenance.get(
        ALICE.tenant_id, run_finish_id(ALICE.tenant_id, run_id or e.run_id)
    )


# -- the order of a run's end, and finalized_at ---------------------------------------------


def test_approvals_are_closed_before_the_run_turns_terminal_and_finalized_at_is_set_last() -> None:
    f = EngineFlow([EMAIL_PLAN])
    f.start()
    assert f.orch.advance("run1").status is RunStatus.PAUSED_FOR_APPROVAL
    assert f.runs.get("run1").finalized_at is None  # paused on purpose: not finished
    f.orch.cancel("run1", by="alice")
    run = f.runs.get("run1")
    assert run.status is RunStatus.CANCELLED and run.finalized_at is not None
    ending = types(f)[-2:]
    assert ending == ["approval.closed", "run.cancelled"]


def test_every_ending_sets_finalized_at() -> None:
    done = EngineFlow([INTERNAL_PLAN])
    done.start()
    assert done.orch.advance("run1").status is RunStatus.COMPLETED
    assert done.runs.get("run1").finalized_at == done.runs.get("run1").completed_at
    rejected = EngineFlow([EMAIL_PLAN])
    rejected.start()
    rejected.orch.advance("run1")
    rejected.reject_open()
    assert rejected.orch.advance("run1").status is RunStatus.DENIED
    assert rejected.runs.get("run1").finalized_at is not None


def test_a_failing_required_hook_leaves_the_run_unfinished_until_an_advance_finishes_it() -> None:
    anchored: list[RunRecord] = []
    f = EngineFlow([INTERNAL_PLAN], on_finished=anchored.append)
    calls: list[str] = []

    def required(run: RunRecord) -> bool:
        calls.append(run.run_id)
        if len(calls) == 1:
            raise RuntimeError("settling failed")
        return True

    f.orch._settle_finished = required
    f.start()
    run = f.orch.advance("run1")
    assert run.status is RunStatus.COMPLETED and run.finalized_at is None
    assert anchored == []  # best-effort anchoring follows the mark, never precedes it
    run = f.orch.advance("run1")
    assert run.finalized_at is not None and len(calls) == 2
    assert [r.run_id for r in anchored] == ["run1"]
    f.orch.advance("run1")
    assert len(calls) == 2 and len(anchored) == 1  # finished: nothing runs twice


def test_a_deferring_hook_leaves_the_run_unfinished_and_unanchored() -> None:
    anchored: list[RunRecord] = []
    f = EngineFlow([INTERNAL_PLAN], on_finished=anchored.append)
    ready = [False]
    f.orch._settle_finished = lambda run: ready[0]
    f.start()
    assert f.orch.advance("run1").finalized_at is None and anchored == []
    assert f.orch.advance("run1").finalized_at is None
    ready[0] = True
    assert f.orch.advance("run1").finalized_at is not None and len(anchored) == 1


def test_a_failing_anchor_never_holds_up_finishing() -> None:
    def explode(run: RunRecord) -> None:
        raise RuntimeError("anchor service down")

    f = EngineFlow([INTERNAL_PLAN], on_finished=explode)
    f.start()
    assert f.orch.advance("run1").finalized_at is not None


# -- closure replay (requirement 3) ---------------------------------------------------------


def closed_payload(record: Any, reason: str) -> str:
    return sha256_hex(
        canonical_json(
            {"approval_id": record.approval_id, "step_id": record.step_id, "reason": reason}
        )
    )


def test_a_closure_whose_event_was_lost_is_recorded_once_with_its_own_reason() -> None:
    f = EngineFlow([EMAIL_PLAN])
    f.start()
    f.orch.advance("run1")
    (record,) = f.approval_store.open_approvals()
    # A crash between the closure and its event: the approval is closed, the event missing.
    f.approval_store.record_system_closure(
        record.approval_id, reason="run_cancelled", decided_at=T0
    )
    assert "approval.closed" not in types(f)
    f.approvals.close_for_run("run1", reason="run_failed")  # a replay naming another reason
    f.approvals.close_for_run("run1", reason="run_completed")
    events = [e for e in f.audit.events("run1") if e.type == "approval.closed"]
    assert len(events) == 1
    assert events[0].payload_hash == closed_payload(record, "run_cancelled")


def test_a_recorded_closure_is_never_recorded_again() -> None:
    f = EngineFlow([EMAIL_PLAN])
    f.start()
    f.orch.advance("run1")
    f.orch.cancel("run1", by="alice")
    before = types(f).count("approval.closed")
    f.approvals.close_for_run("run1", reason="run_cancelled")
    f.orch.advance("run1")
    assert before == 1 and types(f).count("approval.closed") == 1


# -- TA-V12: a cancel registered, then the caller crashes -------------------------------------


def test_ta_v12_a_registered_cancel_whose_caller_crashed_is_finished_by_the_next_advance() -> None:
    f = EngineFlow([EMAIL_PLAN])
    f.start()
    f.orch.advance("run1")
    with f.gate.exclusive("run1"):  # the caller registers, then crashes before its release
        f.orch.register_cancel("run1", by="alice")
    assert f.runs.get("run1").status is RunStatus.PAUSED_FOR_APPROVAL
    run = f.orch.advance("run1")
    assert run.status is RunStatus.CANCELLED and run.finalized_at is not None
    assert f.approval_store.open_approvals() == []


def test_ta_v12_the_sweep_finishes_a_registered_cancel_with_no_advance(tmp_path: Path) -> None:
    e = Env(tmp_path)
    with e.stores.gate.exclusive(e.run_id):
        e.orch.register_cancel(e.run_id, by=ALICE.user_id)
    tick(e, 0)
    job = finish_job(e)
    assert job is not None and job.result is None  # submitted; finished only once it's seen
    run = e.stores.runs.get(e.run_id)
    assert run.status is RunStatus.CANCELLED and run.finalized_at is not None
    assert e.calls == []
    tick(e)
    job = finish_job(e)
    assert job is not None and job.continued and job.result == {"outcome": "finished", "code": None}


# -- TA-V13: another worker's step executing -------------------------------------------------


def test_ta_v13_a_cancel_while_another_workers_write_executes_is_pending_then_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = EngineFlow([INTERNAL_PLAN])
    # A timeout after sending: retryable, and the first try may have reached the target.
    f.connector.script = [None, ToolTransientError("timeout")]
    calls = {"n": 0}
    reached, go = threading.Event(), threading.Event()
    real = f.executor._tools["crm.write_assessment"]

    def second_try_held(args: Any, call: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            reached.set()
            assert go.wait(WAIT)
        return real(args, call)

    f.executor._tools["crm.write_assessment"] = second_try_held
    f.start()
    worker = threading.Thread(target=lambda: f.orch.advance("run1"))
    worker.start()
    assert reached.wait(WAIT)
    try:
        run, outcome = f.orch.cancel("run1", by="alice")
        assert outcome == "pending" and run.status is RunStatus.RUNNING
        attempts = f.executions.attempts("run1", "assess")
        assert [a.status for a in attempts] == ["failed", "started"]
        assert attempts[0].reached_target is None
        from gawe.core.cancel import step_state

        state = step_state(f.steps.get("run1", "assess").status, write=True, attempts=attempts)
        assert state == "uncertain"
    finally:
        go.set()
        worker.join(WAIT)
    run = f.runs.get("run1")
    assert run.status is RunStatus.CANCELLED and run.finalized_at is not None
    assert f.step_status("assess") == "succeeded"  # settled by its worker, then finished


# -- TA-V19: a step left executing -----------------------------------------------------------


def crash_the_read(e: Env) -> None:
    def crash() -> None:
        raise Crash()

    wrap_tool(e, "clm.get_contract", crash)
    with pytest.raises(Crash):
        e.advance()


def test_ta_v19_within_the_lease_pending_past_it_the_sweep_finishes_with_no_advance(
    tmp_path: Path,
) -> None:
    e = Env(tmp_path, steps=READ_THEN_WRITE)
    crash_the_read(e)
    view = e.service.cancel_run(ALICE, e.run_id)
    assert view.cancel is not None and view.cancel.outcome == "pending"
    assert states(view) == {"get": "running", "write": "stopped"}
    tick(e, 60)  # within the five-minute lease: the worker may be alive
    assert e.stores.runs.get(e.run_id).status is RunStatus.RUNNING
    tick(e, 300)  # past it: taken over by the sweep, no advance from here
    run = e.stores.runs.get(e.run_id)
    assert run.status is RunStatus.CANCELLED and run.finalized_at is not None
    get = e.stores.steps.get(e.run_id, "get")
    assert (get.status, get.error) == (StepStatus.FAILED, "cancelled")
    (abandoned,) = e.stores.executions.attempts(e.run_id, "get")
    assert (abandoned.error, abandoned.reached_target) == ("lease_expired", None)
    assert states(e.service.get_run(ALICE, e.run_id)) == {"get": "failed_read", "write": "stopped"}
    assert e.calls == []


def test_ta_v19_past_the_lease_the_cancel_itself_finishes_the_run() -> None:
    f = EngineFlow([INTERNAL_PLAN])
    f.connector.script = [None, Crash()]
    f.start()
    with pytest.raises(Crash):
        f.orch.advance("run1")
    f.clock.advance(minutes=6)
    run, outcome = f.orch.cancel("run1", by="alice")
    assert outcome == "cancelled" and run.status is RunStatus.CANCELLED
    assessed = f.steps.get("run1", "assess")
    assert (assessed.status, assessed.error) == (StepStatus.FAILED, "cancelled")
    assert [a.error for a in f.executions.attempts("run1", "assess")] == ["lease_expired"]
    assert run.finalized_at is not None


def test_ta_v19_a_write_whose_read_back_ends_unknown_stays_uncertain(tmp_path: Path) -> None:
    e = Env(tmp_path)
    e.target.visible_at = e.clock.now + timedelta(days=1)
    replies: list[Any] = []

    class Held(list[Any]):
        def append(self, call: Any) -> None:
            replies.append(e.service.cancel_run(ALICE, e.run_id))
            super().append(call)

    e.calls = Held()
    assert e.advance() is RunStatus.CANCELLED
    assert e.stores.runs.get(e.run_id).finalized_at is not None
    for _ in range(12):  # past the five-minute verification deadline
        tick(e)
    write = e.stores.steps.get(e.run_id, "write")
    assert write.status is StepStatus.VERIFICATION_UNKNOWN
    assert states(e.service.get_run(ALICE, e.run_id)) == {"write": "uncertain"}


# A settings run cancelled with a crash at each finishing boundary, then a restart and the sweep.

ADMIN = Identity(ALICE.tenant_id, "dana", frozenset({"admin"}))
SECURITY = Identity(ALICE.tenant_id, "sam", frozenset({"security_admin"}))


def crash_once(
    monkeypatch: pytest.MonkeyPatch,
    target: Any,
    name: str,
    when: Callable[..., bool],
    error: BaseException,
) -> None:
    real, fired = getattr(target, name), [False]

    def crashing(*args: Any, **kwargs: Any) -> Any:
        if not fired[0] and when(*args, **kwargs):
            fired[0] = True
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, crashing)


BOUNDARIES = [
    "before_closing",
    "between_a_closure_and_its_event",
    "before_terminal",
    "before_the_hook",
    "a_failing_hook",
    "before_finalized_at",
]


@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_ta_v19_a_settings_run_cancelled_with_a_crash_at_each_finishing_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    clock, stores = Clock(), memory_stores()

    def start() -> Any:
        return assemble(
            cr.bundle(tmp_path),
            stores=stores,
            signer=signer(),
            provider=FakeProvider([]),
            background=InlineBackground(),
            clock=clock,
        )

    service = start()
    proposal, view = service.propose_settings(
        ADMIN, {**dict(cr.DEFAULT_SETTINGS), "large_deal_threshold": 250000}
    )
    run_id = view.run_id
    assert view.status == "paused_for_approval"
    (item,) = [i for i in service.inbox(SECURITY) if i.run_id == run_id]

    def decide() -> None:
        with pytest.raises(ConflictError):
            service.decide(
                SECURITY, item.approval_id, decision="approved", action_hash=item.action_hash
            )

    m = monkeypatch
    if boundary == "before_closing":
        crash_once(m, stores.approvals, "record_system_closure", lambda *a, **k: True, Crash())
    elif boundary == "between_a_closure_and_its_event":
        crash_once(
            m, AuditLog, "record", lambda self, r, t, *a, **k: t == "approval.closed", Crash()
        )
    elif boundary == "before_terminal":
        crash_once(
            m,
            stores.runs,
            "transition",
            lambda *a, **k: k.get("to") is RunStatus.CANCELLED,
            Crash(),
        )
    elif boundary == "before_the_hook":
        crash_once(m, SettingsChanges, "finished", lambda *a, **k: True, Crash())
    elif boundary == "a_failing_hook":
        crash_once(m, SettingsChanges, "finished", lambda *a, **k: True, RuntimeError("store down"))
    else:
        crash_once(m, stores.runs, "update", lambda *a, **k: "finalized_at" in k, Crash())

    if boundary == "a_failing_hook":
        # An ordinary failure: the run is left unfinished, so the cancel isn't done yet.
        view = service.cancel_run(ADMIN, run_id)
        assert view.cancel is not None and view.cancel.outcome == "pending"
        again = service.get_run(ADMIN, run_id).cancel
        assert again is not None and again.outcome == "pending"
        proposed = stores.settings.get(ADMIN.tenant_id, "contract_review", proposal.version)
        assert proposed is not None and proposed.state == "proposed"
    else:
        with pytest.raises(Crash):
            service.cancel_run(ADMIN, run_id)
    assert stores.runs.get(run_id).finalized_at is None
    decide()

    service = start()  # the restart, then the sweep
    service.recover_interrupted()
    decide()
    for _ in range(3):
        clock.advance(seconds=30)
        assert service.maintenance_runner is not None
        service.maintenance_runner.tick()

    run = stores.runs.get(run_id)
    assert run.status is RunStatus.CANCELLED and run.finalized_at is not None
    finished_view = service.get_run(ADMIN, run_id).cancel
    assert finished_view is not None and finished_view.outcome == "cancelled"
    settled = stores.settings.get(ADMIN.tenant_id, "contract_review", proposal.version)
    assert settled is not None and settled.state == "rejected"
    decide()
    audit = [e.type for e in stores.audit.events(run_id)]
    assert audit.count("approval.closed") == 1 and audit.count("run.cancelled") == 1
    assert audit.index("approval.closed") < audit.index("run.cancelled")
    job = stores.maintenance.get(ADMIN.tenant_id, run_finish_id(ADMIN.tenant_id, run_id))
    assert job is None or job.result is None or job.result["outcome"] == "finished"


def test_startup_recovery_finishes_a_terminal_run_without_finalized_at() -> None:
    f = EngineFlow([INTERNAL_PLAN])
    f.orch._settle_finished = lambda run: False
    f.start()
    assert f.orch.advance("run1").finalized_at is None
    f.orch._settle_finished = None
    assert resume_interrupted(f.runs, lambda run_id: f.orch.advance(run_id)) == ["run1"]
    assert f.runs.get("run1").finalized_at is not None
    assert resume_interrupted(f.runs, lambda run_id: f.orch.advance(run_id)) == []


# -- TA-V16's second half: an undo cancelled while its restore is read back ------------------


def undo_awaiting_readback(tmp_path: Path, visible_after: timedelta) -> tuple[Env, str]:
    """An undo run whose accepted restore is awaiting read-back, then cancelled."""
    e = Env(tmp_path, args={"contract_id": "C-1001", "risk_level": "high", "summary": "new"})
    e.clm.set_assessment(
        "seed", "C-1001", "low", "before", contract_version=e.clm.contract_version("C-1001")
    )
    assert e.advance() is RunStatus.COMPLETED
    undone = e.service.request_undo(ALICE, e.run_id, "write")
    assert undone.status == "paused_for_approval"
    e.target.visible_at = e.clock.now + visible_after
    restore = next(i for i in e.service.inbox(BOB) if i.run_id == undone.run_id)
    e.service.decide(BOB, restore.approval_id, decision="approved", action_hash=restore.action_hash)
    assert e.stores.steps.get(undone.run_id, "restore").status is StepStatus.AWAITING_READBACK
    view = e.service.cancel_run(ALICE, undone.run_id)
    assert view.status == "cancelled"
    run = e.stores.runs.get(undone.run_id)
    assert run.finalized_at is None  # deferred: the restore's outcome isn't known yet
    (record,) = e.stores.undo.for_run(ALICE.tenant_id, e.run_id)
    assert record.state == "requested"
    reported = env_types(e)
    assert "step.undone" not in reported and "step.undo_failed" not in reported
    return e, undone.run_id


def test_ta_v16_a_late_agreement_marks_the_undo_used_and_reports_undone(tmp_path: Path) -> None:
    e, undo_run = undo_awaiting_readback(tmp_path, timedelta(seconds=60))
    for _ in range(4):
        tick(e)
    (record,) = e.stores.undo.for_run(ALICE.tenant_id, e.run_id)
    assert record.state == "used"
    reported = env_types(e)
    assert reported.count("step.undone") == 1 and "step.undo_failed" not in reported
    assert e.stores.runs.get(undo_run).finalized_at is not None


def test_ta_v16_a_read_back_ending_unknown_reports_undo_failed_once(tmp_path: Path) -> None:
    e, undo_run = undo_awaiting_readback(tmp_path, timedelta(days=1))
    for _ in range(14):  # past the restore's five-minute verification deadline
        tick(e)
    (record,) = e.stores.undo.for_run(ALICE.tenant_id, e.run_id)
    assert record.state == "failed"
    reported = env_types(e)
    assert reported.count("step.undo_failed") == 1 and "step.undone" not in reported
    assert e.stores.runs.get(undo_run).finalized_at is not None


# -- the run_finish jobs: repeated and raced scheduling -------------------------------------


def live_run(runs: InMemoryRunStore, run_id: str, *, created: Any = T0) -> RunRecord:
    runs.add(
        RunRecord(
            run_id=run_id,
            tenant_id="t1",
            acting_user_id="alice",
            roles=("case_manager",),
            objective="o",
            profile="contract_review",
            created_at=created,
        )
    )
    return runs.update(run_id, cancel_requested_at=created, cancel_requested_by="alice")


def test_scheduling_twice_or_racing_adds_one_unchanged_job() -> None:
    runs, jobs = InMemoryRunStore(), InMemoryMaintenanceStore()
    run = live_run(runs, "r1")
    sweep = RunFinishJobs(jobs, runs, lambda run_id: None)
    added: list[int] = []
    barrier = threading.Barrier(4)

    def schedule() -> None:
        barrier.wait(WAIT)
        added.append(sweep.schedule(T0))

    threads = [threading.Thread(target=schedule) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(WAIT)
    assert sum(added) == 1 and sweep.schedule(T0) == 0
    job = jobs.get("t1", run_finish_id("t1", "r1"))
    assert job == run_finish_job(run) and job.revision == 0
    assert (job.created_at, job.deadline, job.operation_key) == (T0, T0 + LIFETIME, job.job_id)
    assert (job.plan_version, job.step_id, job.action_hash) == (None, None, None)


def test_a_delayed_advance_is_finished_only_once_finalized_at_is_seen() -> None:
    f = EngineFlow([EMAIL_PLAN])
    f.start()
    f.orch.advance("run1")
    with f.gate.exclusive("run1"):
        f.orch.register_cancel("run1", by="alice")
    jobs, queued = InMemoryMaintenanceStore(), []
    sweep = RunFinishJobs(jobs, f.runs, queued.append)  # the driver runs later, elsewhere
    runner = MaintenanceRunner(store=jobs, handlers=[sweep], clock=f.clock, retry_after=INTERVAL)
    runner.tick()
    job = jobs.get("t1", run_finish_id("t1", "run1"))
    assert queued == ["run1"] and job is not None and job.result is None
    assert job.due_at == f.clock.now + INTERVAL
    f.clock.advance(seconds=30)
    runner.tick()  # still not advanced: submitted again, never marked finished
    assert queued == ["run1", "run1"] and jobs.get("t1", job.job_id).result is None
    f.orch.advance("run1")  # the delayed advance finally runs
    f.clock.advance(seconds=30)
    runner.tick()
    done = jobs.get("t1", job.job_id)
    assert done is not None and done.result == {"outcome": "finished", "code": None}
    assert done.continued and len(queued) == 2


def test_a_terminal_run_with_neither_timestamp_schedules_from_its_creation() -> None:
    run = RunRecord(
        run_id="r1",
        tenant_id="t1",
        acting_user_id="alice",
        roles=("case_manager",),
        objective="o",
        profile="contract_review",
        status=RunStatus.COMPLETED,
        created_at=T0,
    )
    job = run_finish_job(run)
    assert (job.created_at, job.due_at, job.deadline) == (T0, T0, T0 + LIFETIME)


def test_an_overdue_failing_job_doesnt_take_consecutive_ticks_from_newer_work() -> None:
    runs, jobs = InMemoryRunStore(), InMemoryMaintenanceStore()
    now = T0 + timedelta(days=3)
    live_run(runs, "old", created=T0)  # its job is two days past its deadline
    live_run(runs, "new", created=now)
    driven: list[str] = []

    def drive(run_id: str) -> None:
        driven.append(run_id)
        raise RuntimeError("driver down")

    runner = MaintenanceRunner(
        store=jobs,
        handlers=[RunFinishJobs(jobs, runs, drive)],
        clock=lambda: now,
        max_jobs=1,
        retry_after=INTERVAL,
    )
    runner.tick(now)
    runner.tick(now)
    assert driven == ["old", "new"]
    old = jobs.get("t1", run_finish_id("t1", "old"))
    assert old is not None and old.due_at == now + INTERVAL > old.deadline


# -- review of S7: a cancel registered before the run was planned ---------------------------


def _cancel_registered_before_planning(tmp_path: Path) -> Env:
    """The run exists, unplanned; the cancel is registered and its caller dies before its
    release finishes it."""
    e = Env(tmp_path)
    assert e.stores.runs.get(e.run_id).status is RunStatus.CREATED
    with e.orch._gate.exclusive(e.run_id):
        e.orch.register_cancel(e.run_id, by=ALICE.user_id)
    return e


def test_a_cancel_before_planning_is_finished_by_the_api_without_asking_the_planner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = _cancel_registered_before_planning(tmp_path)

    def no_plan(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a cancelled run must not be planned")

    monkeypatch.setattr(e.orch, "_plan", no_plan)
    run = e.orch.advance(e.run_id)
    assert run.status is RunStatus.CANCELLED and run.finalized_at is not None


def test_a_cancel_before_planning_is_finished_by_the_standalone_sweep(tmp_path: Path) -> None:
    from gawe.api.wiring import build_engine

    e = _cancel_registered_before_planning(tmp_path)
    engine = build_engine(e.bundle, stores=e.stores, signer=signer(), provider=None, clock=e.clock)
    beats = {b.kind: b for b in engine.runner.tick()}
    assert beats["run_finish"].status == "ok"
    run = e.stores.runs.get(e.run_id)
    assert run.status is RunStatus.CANCELLED and run.finalized_at is not None


def test_runs_past_one_batch_are_scheduled_on_a_later_pass() -> None:
    """Review of S7: 201 runs to finish, a batch of 200. Runs that already have a job don't
    hide the 201st from the next pass."""
    runs, jobs = InMemoryRunStore(), InMemoryMaintenanceStore()
    for i in range(201):
        live_run(runs, f"r{i:03}", created=T0 + timedelta(seconds=i))
    sweep = RunFinishJobs(jobs, runs, lambda run_id: None)
    assert [sweep.schedule(T0) for _ in range(4)] == [200, 1, 0, 0]
    assert jobs.get("t1", run_finish_id("t1", "r200")) is not None


def test_a_run_unfinished_past_its_deadline_raises_the_overdue_alarm() -> None:
    """Review of S7: the heartbeat's overdue count, for runs still unfinished a day on."""
    runs, jobs = InMemoryRunStore(), InMemoryMaintenanceStore()
    live_run(runs, "r1")
    now = [T0]
    sweep = RunFinishJobs(jobs, runs, lambda run_id: None)
    runner = MaintenanceRunner(store=jobs, handlers=[sweep], clock=lambda: now[0])
    (beat,) = runner.tick()
    assert beat.overdue_active == 0
    now[0] = T0 + timedelta(days=3)
    beats = [runner.tick()[0], runner.tick()[0]]
    assert [b.overdue_active for b in beats] == [1, 1]
    assert assess(beats, now=now[0], stale_after=timedelta(hours=1)).overdue_active


@pytest.mark.parametrize("created", [0, 1], ids=["no-steps", "one-of-two"])
@pytest.mark.parametrize("path", ["cancel", "advance", "sweep"])
def test_a_cancel_after_a_partly_created_plan_creates_the_rest_and_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, created: int, path: str
) -> None:
    """Review of S7's fix: the plan is persisted, the process dies after creating `created` of
    its two steps, and the run is cancelled. Every path finishes it with no tool call."""
    from gawe.api.wiring import build_engine

    e = Env(tmp_path, downstream=True)
    add, calls = e.stores.steps.add, [0]

    def dies(record: Any) -> None:
        if calls[0] == created:
            raise Crash("the process died while creating the plan's steps")
        calls[0] += 1
        add(record)

    monkeypatch.setattr(e.stores.steps, "add", dies)
    with pytest.raises(Crash):
        e.advance()
    monkeypatch.undo()
    run = e.stores.runs.get(e.run_id)
    assert run.status is RunStatus.PLANNING and run.plan is not None
    if path == "cancel":
        e.orch.cancel(e.run_id, by=ALICE.user_id)
    else:
        with e.orch._gate.exclusive(e.run_id):
            e.orch.register_cancel(e.run_id, by=ALICE.user_id)  # the caller dies here
        if path == "advance":
            e.orch.advance(e.run_id)
        else:
            engine = build_engine(
                e.bundle, stores=e.stores, signer=signer(), provider=None, clock=e.clock
            )
            assert all(b.status == "ok" for b in engine.runner.tick())
    run = e.stores.runs.get(e.run_id)
    assert run.status is RunStatus.CANCELLED and run.finalized_at is not None
    assert {s: e.stores.steps.get(e.run_id, s).error for s in ("write", "next")} == {
        "write": "cancelled",
        "next": "cancelled",
    }
    assert e.calls == []
