"""M39 S6: the cancel gate (D7). Registration and admission ordered by a reader-writer gate per
run; terminal transitions through it; the release on every return of `advance`; the cancel's
per-step states. TA-V11, V17 and V18, the gate itself and the state table."""

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.engine_flow import EMAIL_PLAN, INTERNAL_PLAN, EngineFlow, plan_of, step
from tests.flow import T0
from tests.unit.test_write_readback import ALICE, Env

from gawe.connectors.base import TransientConnectorError
from gawe.core.approvals import RunFinishedError
from gawe.core.cancel import (
    GateReentryError,
    InMemoryCancelGate,
    admit,
    step_state,
)
from gawe.core.records import ExecutionRecord
from gawe.core.statemachine import RunStatus, StepStatus
from gawe.engine.orchestrator import Orchestrator

WAIT = 5.0


# -- the record of admissions and registration -------------------------------------------


class Order:
    """What was admitted and when the cancel registered, in the order the gate allowed. Both
    entries are written inside the gate, as the temporal harness writes them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, gate: Any, orch: Orchestrator) -> None:
        self.entries: list[tuple[str, ...]] = []
        self._lock = threading.Lock()
        admitted, register = gate.admitted, orch.register_cancel

        def record_admitted(run_id: str, kind: str, **what: Any) -> None:
            self._append(("admitted", kind, str(what.get("step"))))
            admitted(run_id, kind, **what)

        def record_registered(run_id: str, *, by: str) -> Any:
            run = register(run_id, by=by)
            if run.cancel_requested_at is not None:
                self._append(("registered",))
            return run

        monkeypatch.setattr(gate, "admitted", record_admitted)
        monkeypatch.setattr(orch, "register_cancel", record_registered)

    def _append(self, entry: tuple[str, ...]) -> None:
        with self._lock:
            self.entries.append(entry)

    def admitted(self) -> list[tuple[str, str]]:
        return [(e[1], e[2]) for e in self.entries if e[0] == "admitted"]

    def admitted_after_registration(self) -> list[tuple[str, ...]]:
        if ("registered",) not in self.entries:
            return []
        return self.entries[self.entries.index(("registered",)) + 1 :]


def states(view: Any) -> dict[str, str]:
    assert view.cancel is not None
    return {s.step_id: s.state for s in view.cancel.steps}


READ_THEN_WRITE = [
    {"id": "get", "tool": "clm.get_contract", "args": {"contract_id": "C-1001"}, "depends_on": []},
    {
        "id": "write",
        "tool": "crm.write_assessment",
        "args": {"contract_id": "C-1001", "risk_level": "medium", "summary": "Reviewed."},
        "depends_on": ["get"],
    },
]


def wrap_tool(e: Env, tool: str, before: Callable[[], None], *, fail: bool = False) -> None:
    """Run `before` inside the tool's invocation (its attempt admitted), then call the tool,
    or fail it permanently."""
    tools = e.orch._executor._tools
    real = tools[tool]

    def wrapped(args: Any, call: Any) -> Any:
        before()
        if fail:
            raise RuntimeError("target down")
        return real(args, call)

    tools[tool] = wrapped


# -- the gate -----------------------------------------------------------------------------


def test_shared_holders_overlap_and_exclusive_waits_for_them() -> None:
    gate = InMemoryCancelGate()
    inside = threading.Event()
    leave = threading.Event()
    order: list[str] = []

    def reader() -> None:
        with gate.shared("r"):
            inside.set()
            leave.wait(WAIT)
            order.append("reader out")

    t = threading.Thread(target=reader)
    t.start()
    assert inside.wait(WAIT)
    with gate.shared("r"):  # a second admission isn't held up by the first
        order.append("second reader")

    def writer() -> None:
        with gate.exclusive("r"):
            order.append("writer")

    w = threading.Thread(target=writer)
    w.start()
    time.sleep(0.1)
    assert w.is_alive() and "writer" not in order  # waits for the open admission
    leave.set()
    t.join(WAIT)
    w.join(WAIT)
    assert order == ["second reader", "reader out", "writer"]


def test_an_admission_waits_for_a_registration() -> None:
    gate = InMemoryCancelGate()
    inside, leave = threading.Event(), threading.Event()
    order: list[str] = []

    def writer() -> None:
        with gate.exclusive("r"):
            inside.set()
            leave.wait(WAIT)
            order.append("registered")

    w = threading.Thread(target=writer)
    w.start()
    assert inside.wait(WAIT)
    r = threading.Thread(target=lambda: admit(gate, None, "r", "step", lambda: order.append("in")))
    r.start()
    time.sleep(0.1)
    assert order == []
    leave.set()
    w.join(WAIT)
    r.join(WAIT)
    assert order == ["registered", "in"]


def test_the_gate_is_never_taken_twice_by_one_thread() -> None:
    gate = InMemoryCancelGate()
    with gate.shared("r"):
        with pytest.raises(GateReentryError), gate.shared("r"):
            pass
        with pytest.raises(GateReentryError), gate.exclusive("r"):
            pass
        with gate.shared("another run"):
            pass
    with gate.exclusive("r"):  # released: free again
        pass


def test_admit_starts_nothing_once_a_cancel_is_registered() -> None:
    gate = InMemoryCancelGate()
    started: list[str] = []
    assert admit(gate, lambda run_id: "cancelled", "r", "step", lambda: started.append("x")) == (
        "cancelled",
        None,
    )
    assert admit(gate, lambda run_id: None, "r", "step", lambda: started.append("y") or 7) == (
        None,
        7,
    )
    assert started == ["y"]


# -- the per-step state table ---------------------------------------------------------------


def attempt(status: str = "failed", reached: bool | None = None) -> ExecutionRecord:
    closed = status != "started"
    return ExecutionRecord(
        run_id="r",
        step_id="s",
        attempt=1,
        idempotency_key="k",
        status=status,  # type: ignore[arg-type]
        started_at=T0,
        finished_at=T0 if closed else None,
        error="x" if status == "failed" else None,
        reached_target=reached if closed else None,
        retryable=False if status == "failed" else None,
    )


S = StepStatus


@pytest.mark.parametrize(
    ("status", "write", "attempts", "intent", "expected"),
    [
        (S.PENDING, False, [], None, "stopped"),
        (S.AWAITING_APPROVAL, True, [], None, "stopped"),
        (S.FAILED, True, [], {"outcome": "not_dispatched"}, "stopped"),
        (S.EXECUTING, True, [], None, "stopped"),
        (S.SUCCEEDED, False, [attempt("succeeded")], None, "completed_read"),
        (S.EXECUTING, False, [attempt("started")], None, "running"),
        (S.VERIFYING, False, [attempt("succeeded")], None, "running"),
        (S.FAILED, False, [attempt("failed", None)], None, "failed_read"),
        (S.SUCCEEDED, True, [attempt("succeeded")], {"outcome": "agreement"}, "confirmed"),
        (S.VERIFICATION_BLOCKED, True, [attempt("succeeded")], None, "disputed"),
        (S.AWAITING_READBACK, True, [attempt("succeeded")], None, "uncertain"),
        (S.VERIFICATION_UNKNOWN, True, [attempt("succeeded")], None, "uncertain"),
        (S.EXECUTING, True, [attempt("started")], None, "running"),
        (S.EXECUTING, True, [attempt("failed", False), attempt("started")], None, "running"),
        (S.EXECUTING, True, [attempt("failed", None), attempt("started")], None, "uncertain"),
        (S.FAILED, True, [attempt("failed", False)], None, "not_sent"),
        (S.FAILED, True, [attempt("failed", None)], {"outcome": "not_dispatched"}, "not_sent"),
        (S.READY, True, [attempt("failed", False)], {"outcome": "recipient_changed"}, "not_sent"),
        (S.FAILED, True, [attempt("failed", None)], None, "uncertain"),
    ],
)
def test_every_step_maps_to_exactly_one_state(
    status: StepStatus,
    write: bool,
    attempts: list[ExecutionRecord],
    intent: dict[str, Any] | None,
    expected: str,
) -> None:
    assert step_state(status, write=write, attempts=attempts, intent_result=intent) == expected


# -- registration, the response and decisions -------------------------------------------------


def test_a_second_cancel_registers_nothing_and_a_finished_run_reports_already_finished() -> None:
    f = EngineFlow([INTERNAL_PLAN])
    f.start()
    assert f.orch.advance("run1").status is RunStatus.COMPLETED
    run, outcome = f.orch.cancel("run1", by="alice")
    assert (run.status, outcome, run.cancel_requested_at) == (
        RunStatus.COMPLETED,
        "already_finished",
        None,
    )
    assert "run.cancel_requested" not in f.audit_types()

    g = EngineFlow([EMAIL_PLAN])
    g.start()
    g.orch.advance("run1")
    first, outcome = g.orch.cancel("run1", by="alice")
    assert outcome == "cancelled"
    again, outcome = g.orch.cancel("run1", by="bob")
    assert outcome == "cancelled" and again.cancel_requested_by == "alice"
    assert g.audit_types().count("run.cancel_requested") == 1


def test_an_approval_cant_be_decided_once_a_cancel_is_registered() -> None:
    # Requirement 1: from registration on, before the approvals are closed.
    f = EngineFlow([EMAIL_PLAN])
    f.start()
    f.orch.advance("run1")
    (open_approval,) = f.approval_store.open_approvals()
    lock = f.orch._lock_for("run1")
    lock.acquire()  # a pass holds the run, so the cancel is only registered
    try:
        _, outcome = f.orch.cancel("run1", by="alice")
        assert outcome == "pending"
        with pytest.raises(RunFinishedError):
            f.approve_open()
        assert f.approval_store.get(open_approval.approval_id).is_open
        assert f.audit_types()[-1] == "approval.refused"  # reason run_finished, by hash
    finally:
        lock.release()
    assert f.orch.advance("run1").status is RunStatus.CANCELLED
    closed = f.approval_store.get(open_approval.approval_id)
    assert (closed.decision, closed.decided_by) == ("rejected", "gawe.system")


def test_the_run_view_carries_the_cancel_block_once_registered(tmp_path: Path) -> None:
    e = Env(tmp_path, steps=READ_THEN_WRITE)
    assert e.service.get_run(ALICE, e.run_id).cancel is None
    assert e.advance() is RunStatus.COMPLETED
    view = e.service.cancel_run(ALICE, e.run_id)
    assert view.cancel is not None and view.cancel.outcome == "already_finished"
    assert states(view) == {"get": "completed_read", "write": "confirmed"}
    assert e.service.get_run(ALICE, e.run_id).cancel is None  # nothing was registered


# -- TA-V11: a cancel between a check and an admission ---------------------------------------


def test_ta_v11_a_cancel_between_the_last_check_and_a_writes_attempt_admits_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = Env(tmp_path)
    order = Order(monkeypatch, e.stores.gate, e.orch)
    resolver = e.orch._executor.verification
    assert resolver is not None
    renew = resolver.renew_dispatch

    def cancel_then_renew(*args: Any, **kwargs: Any) -> Any:
        if ("registered",) not in order.entries:
            e.service.cancel_run(ALICE, e.run_id)  # the pass holds the run: pending
        return renew(*args, **kwargs)

    monkeypatch.setattr(resolver, "renew_dispatch", cancel_then_renew)
    assert e.advance() is RunStatus.CANCELLED
    assert e.calls == [] and e.target.records() == []
    assert e.stores.executions.attempts(e.run_id, "write") == []
    assert e.job.result == {"outcome": "not_dispatched", "code": "cancelled"}
    assert e.stores.steps.get(e.run_id, "write").error == "cancelled"
    assert order.admitted() == [("step", "write")]
    assert order.admitted_after_registration() == []
    assert states(e.service.get_run(ALICE, e.run_id)) == {"write": "stopped"}


def test_ta_v11_a_cancel_before_a_reads_retry_admits_no_retry() -> None:
    f = EngineFlow([plan_of(step("risks", "contracts.extract_risks", {"document_id": "d1"}))])
    f.connector.script = [TransientConnectorError("busy")]
    order = Order(pytest.MonkeyPatch(), f.gate, f.orch)
    f.executor._sleep = lambda _: f.orch.cancel("run1", by="alice")  # type: ignore[method-assign]
    f.start()
    assert f.orch.advance("run1").status is RunStatus.CANCELLED
    attempts = f.executions.attempts("run1", "risks")
    assert [(a.attempt, a.status) for a in attempts] == [(1, "failed")]
    assert len(f.connector.calls) == 1
    assert f.steps.get("run1", "risks").error == "cancelled"
    assert order.admitted() == [("step", "risks"), ("attempt", "risks")]
    assert order.admitted_after_registration() == []
    assert step_state(StepStatus.FAILED, write=False, attempts=attempts) == "failed_read"


def test_ta_v11_a_cancel_before_an_approval_request_requests_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = EngineFlow([EMAIL_PLAN])
    order = Order(monkeypatch, f.gate, f.orch)
    state_for = f.approvals.state_for

    def cancel_then_read(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("step_id") == "email" and ("registered",) not in order.entries:
            f.orch.cancel("run1", by="alice")
        return state_for(*args, **kwargs)

    monkeypatch.setattr(f.approvals, "state_for", cancel_then_read)
    f.start()
    assert f.orch.advance("run1").status is RunStatus.CANCELLED
    assert f.approval_store.for_run("run1") == []
    assert f.step_status("email") == "failed"
    assert order.admitted() == [("step", "risks"), ("attempt", "risks"), ("step", "email")]
    assert order.admitted_after_registration() == []


# -- TA-V17: a cancel while a pass holds the run ---------------------------------------------


def test_ta_v17_a_held_read_is_running_then_completed_and_the_write_never_starts(
    tmp_path: Path,
) -> None:
    e = Env(tmp_path, steps=READ_THEN_WRITE)
    replies: list[Any] = []
    wrap_tool(e, "clm.get_contract", lambda: replies.append(e.service.cancel_run(ALICE, e.run_id)))
    assert e.advance() is RunStatus.CANCELLED
    (reply,) = replies
    assert reply.cancel.outcome == "pending" and reply.status == "running"
    assert states(reply) == {"get": "running", "write": "stopped"}
    view = e.service.get_run(ALICE, e.run_id)
    assert view.cancel is not None and view.cancel.outcome == "cancelled"
    assert states(view) == {"get": "completed_read", "write": "stopped"}
    assert e.calls == []


def test_ta_v17_a_failed_read_is_reported_failed_read(tmp_path: Path) -> None:
    e = Env(tmp_path, steps=READ_THEN_WRITE)
    replies: list[Any] = []
    wrap_tool(
        e,
        "clm.get_contract",
        lambda: replies.append(e.service.cancel_run(ALICE, e.run_id)),
        fail=True,
    )
    assert e.advance() is RunStatus.CANCELLED
    assert states(replies[0]) == {"get": "running", "write": "stopped"}
    assert states(e.service.get_run(ALICE, e.run_id)) == {
        "get": "failed_read",
        "write": "stopped",
    }


def test_ta_v17_a_disputed_write_is_reported_disputed(tmp_path: Path) -> None:
    e = Env(tmp_path, downstream=True)
    e.target.applied_override = {"risk_level": "wrong"}
    replies: list[Any] = []

    class Held(list[Any]):
        def append(self, call: Any) -> None:
            replies.append(e.service.cancel_run(ALICE, e.run_id))
            super().append(call)

    e.calls = Held()
    assert e.advance() is RunStatus.CANCELLED
    assert states(replies[0]) == {"write": "running", "next": "stopped"}
    assert len(e.calls) == 1
    assert e.stores.steps.get(e.run_id, "write").status is StepStatus.VERIFICATION_BLOCKED
    assert states(e.service.get_run(ALICE, e.run_id)) == {"write": "disputed", "next": "stopped"}


# -- TA-V18: the pass's release finishes the cancel -------------------------------------------


def hold(
    monkeypatch: pytest.MonkeyPatch, target: Any, name: str, when: Callable[..., bool]
) -> tuple[threading.Event, threading.Event]:
    """Hold the first call of `target.name` that `when` picks, until `go` is set."""
    reached, go = threading.Event(), threading.Event()
    real = getattr(target, name)

    def held(*args: Any, **kwargs: Any) -> Any:
        if not reached.is_set() and when(*args, **kwargs):
            reached.set()
            assert go.wait(WAIT)
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, held)
    return reached, go


def race_cancel(f: EngineFlow, reached: threading.Event, go: threading.Event) -> list[str]:
    """Advance on one thread until it is held inside an admission, send a cancel from another
    (it waits for the admission), then let the pass go. No further advance."""
    passing = threading.Thread(target=lambda: f.orch.advance("run1"))
    passing.start()
    assert reached.wait(WAIT)
    outcomes: list[str] = []
    cancelling = threading.Thread(
        target=lambda: outcomes.append(f.orch.cancel("run1", by="alice")[1])
    )
    cancelling.start()
    time.sleep(0.1)
    assert cancelling.is_alive()  # the registration waits for the admission's gate
    go.set()
    passing.join(WAIT)
    cancelling.join(WAIT)
    assert not passing.is_alive() and not cancelling.is_alive()
    return outcomes


def test_ta_v18_a_cancel_during_the_last_approval_request_is_finished_without_another_advance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = EngineFlow([EMAIL_PLAN])
    order = Order(monkeypatch, f.gate, f.orch)
    reached, go = hold(monkeypatch, f.approval_store, "add", lambda *a, **k: True)
    f.start()
    (outcome,) = race_cancel(f, reached, go)
    assert outcome in {"pending", "cancelled"}  # whichever of the two held the run lock
    assert f.runs.get("run1").status is RunStatus.CANCELLED
    (approval,) = f.approval_store.for_run("run1")  # admitted before the registration...
    assert (approval.decision, approval.decided_by) == ("rejected", "gawe.system")  # ...closed
    assert order.admitted()[-1] == ("approval", "email")
    assert order.admitted_after_registration() == []


def test_ta_v18_a_cancel_during_the_last_attempt_is_finished_without_another_advance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = EngineFlow([INTERNAL_PLAN])
    order = Order(monkeypatch, f.gate, f.orch)
    reached, go = hold(monkeypatch, f.executions, "start", lambda *a, **k: a[1] == "assess")
    f.start()
    (outcome,) = race_cancel(f, reached, go)
    assert outcome in {"pending", "cancelled"}
    # The attempt was admitted first, so it ran; completing then ends the run cancelled.
    assert f.runs.get("run1").status is RunStatus.CANCELLED
    assert f.step_status("assess") == "succeeded" and len(f.connector.effects) == 2
    assert order.admitted()[-1] == ("attempt", "assess")
    assert order.admitted_after_registration() == []


def finish_states(f: EngineFlow) -> dict[str, str]:
    out = {}
    for sid in ("risks", "assess"):
        s = f.steps.get("run1", sid)
        write = f.registry.get(s.tool, s.tool_version).side_effect_class != "read"
        out[sid] = step_state(s.status, write=write, attempts=f.executions.attempts("run1", sid))
    return out


def test_ta_v18_a_cancel_just_before_finishing_ends_the_run_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = EngineFlow([INTERNAL_PLAN])
    real, outcomes = f.orch._finish, []

    def finish(run: Any, to: RunStatus, error: str | None, **kw: Any) -> Any:
        if not outcomes:
            outcomes.append(f.orch.cancel("run1", by="alice")[1])
        return real(run, to, error, **kw)

    monkeypatch.setattr(f.orch, "_finish", finish)
    f.start()
    assert f.orch.advance("run1").status is RunStatus.CANCELLED
    assert outcomes == ["pending"]
    assert finish_states(f) == {"risks": "completed_read", "assess": "confirmed"}
    assert "run.completed" not in f.audit_types()


def test_ta_v18_a_cancel_just_after_finishing_is_already_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = EngineFlow([INTERNAL_PLAN])
    real, outcomes = f.orch._finish, []

    def finish(run: Any, to: RunStatus, error: str | None, **kw: Any) -> Any:
        finished = real(run, to, error, **kw)
        outcomes.append(f.orch.cancel("run1", by="alice")[1])
        return finished

    monkeypatch.setattr(f.orch, "_finish", finish)
    f.start()
    assert f.orch.advance("run1").status is RunStatus.COMPLETED
    assert outcomes == ["already_finished"]
    assert f.runs.get("run1").cancel_requested_at is None


def test_ta_v18_a_pass_ending_on_read_back_finishes_the_cancel_and_read_back_goes_on(
    tmp_path: Path,
) -> None:
    e = Env(tmp_path)
    e.target.visible_at = e.clock.now + timedelta(seconds=60)
    replies: list[Any] = []

    class Held(list[Any]):
        def append(self, call: Any) -> None:
            replies.append(e.service.cancel_run(ALICE, e.run_id))
            super().append(call)

    e.calls = Held()
    assert e.advance() is RunStatus.CANCELLED
    assert states(replies[0]) == {"write": "running"}
    assert e.stores.steps.get(e.run_id, "write").status is StepStatus.AWAITING_READBACK
    assert states(e.service.get_run(ALICE, e.run_id)) == {"write": "uncertain"}
    e.clock.advance(seconds=60)
    assert e.advance() is RunStatus.CANCELLED
    assert e.stores.steps.get(e.run_id, "write").status is StepStatus.SUCCEEDED
    assert states(e.service.get_run(ALICE, e.run_id)) == {"write": "confirmed"}
    assert len(e.calls) == 1


def test_ta_v18_an_advance_that_cant_take_the_run_lock_releases_nothing() -> None:
    f = EngineFlow([EMAIL_PLAN])
    f.start()
    f.orch.advance("run1")
    lock = f.orch._lock_for("run1")
    lock.acquire()  # another driver's pass
    try:
        assert f.orch.cancel("run1", by="alice")[1] == "pending"
        assert f.orch.advance("run1").status is RunStatus.PAUSED_FOR_APPROVAL
        assert f.approval_store.open_approvals() != []
    finally:
        lock.release()
    assert f.runs.get("run1").status is RunStatus.PAUSED_FOR_APPROVAL
    assert f.orch.advance("run1").status is RunStatus.CANCELLED  # the next pass finishes it


def test_a_crashed_pass_releases_the_run_lock_without_finishing_the_cancel() -> None:
    from tests.flow import Crash

    f = EngineFlow([INTERNAL_PLAN])
    f.connector.script = [Crash()]
    f.start()
    with pytest.raises(Crash):
        f.orch.advance("run1")
    assert not f.orch._lock_for("run1").locked()


@pytest.fixture(autouse=True)
def _no_stray_threads() -> Iterator[None]:
    before = threading.active_count()
    yield
    deadline = time.monotonic() + WAIT
    while threading.active_count() > before and time.monotonic() < deadline:
        time.sleep(0.01)


def test_one_run_is_one_lock_however_its_id_is_spelled() -> None:
    """Review of S6: the gate and the engine's run lock key a uuid by its canonical form."""
    from gawe.core.cancel import run_key

    run = str(uuid.uuid4())
    assert {run_key(s) for s in (run, run.upper(), "{" + run + "}", run.replace("-", ""))} == {run}
    assert run_key("run-1") == "run-1"
    gate = InMemoryCancelGate()
    with gate.shared(run), pytest.raises(GateReentryError), gate.exclusive(run.upper()):
        pass
