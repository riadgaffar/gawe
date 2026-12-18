"""A stop ends a run at the next admission, ordered by a gate (M39 D7).

Each run has one **cancel gate**, a reader-writer lock. Registering a cancel takes it
exclusively; admitting new work takes it shared. An admission reads the run's cancel request
and, if there is none, writes the record that starts the work, all while the gate is held. So
either the admission commits first (that work was admitted before the cancel) or the
registration does (the admission sees it and starts nothing). "Check clear, cancel commits,
work starts" can't happen.

Admitted work: starting a step (PENDING to READY), requesting an approval (D4's fresh request
included), and starting an attempt, a retry and a read's retry included. A human approval
decision and every transition of a run into a terminal status also take the gate shared.

An admission is also refused once a step of the run has failed with a run-ending authority
code (M39 D5): the run is over, so nothing more starts, while writes already sent keep being
read back. The refusal carries its reason, `cancelled` or that code, and the refused work fails
with it.

The gate isn't re-entrant: a thread that holds it for a run never takes it again for that run.
Postgres queues a shared request behind a waiting exclusive one, so a nested shared acquire
could wait on a registration that waits on it. Both gates refuse the nesting outright.

**What a cancel reports for each step** (`step_state`), from its status, its attempts'
`reached_target` and its intent's result. A step counts as admitted once it has an attempt.

| Step | State |
|---|---|
| Any, no attempt | `stopped`: never admitted |
| A read, `succeeded` | `completed_read` |
| A read, `executing` or `verifying` | `running` |
| A read, any other status | `failed_read` |
| A write, `succeeded` | `confirmed`: sent and read back in agreement |
| A write, `verification_blocked` | `disputed`: target evidence disagrees |
| A write, `awaiting_readback` or `verification_unknown` | `uncertain` |
| A write, in flight, an attempt closed that may have reached the target | `uncertain` |
| A write, in flight (`executing`, `verifying`), otherwise | `running`: no result yet |
| A write, other, its intent unsent, or every attempt closed unreached | `not_sent` |
| A write, any other status, otherwise | `uncertain` |

A read is a tool whose side-effect class is `read`; every other tool is a write. The response
to `cancel` is a snapshot; the run view carries the same block, updated until every step has a
final state. `running` appears only while the cancel is `pending`.
"""

import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Literal, Protocol

from gawe.core.records import ExecutionRecord
from gawe.core.statemachine import StepStatus

CancelState = Literal[
    "confirmed",
    "disputed",
    "uncertain",
    "running",
    "completed_read",
    "failed_read",
    "not_sent",
    "stopped",
]
CancelOutcome = Literal["cancelled", "pending", "already_finished"]
# What an admission started, as the harness's `admitted` entry names it.
AdmissionKind = Literal["step", "approval", "attempt"]

CANCELLED = "cancelled"  # the code a step refused admission fails with

_IN_FLIGHT = frozenset({StepStatus.EXECUTING, StepStatus.VERIFYING})
_UNSENT_OUTCOMES = frozenset({"not_dispatched", "recipient_changed"})


class GateReentryError(RuntimeError):
    """A thread took a run's cancel gate while already holding it."""


class CancelGate(Protocol):
    def shared(self, run_id: str) -> Any:
        """A context manager: admissions, decisions and terminal transitions."""
        ...

    def exclusive(self, run_id: str) -> Any:
        """A context manager: registering a cancel."""
        ...

    def admitted(self, run_id: str, kind: AdmissionKind, **what: Any) -> None:
        """Called after an admission's write commits, before the gate is released. Does
        nothing; the temporal harness wraps it to record the admission."""
        ...


class AdmissionRefusal(Protocol):
    def __call__(self, run_id: str) -> str | None:
        """Why new work in the run is refused: `cancelled`, a run-ending authority code, or
        None when it may start."""
        ...


def refusal(runs: Any, steps: Any, jobs: Any = None) -> AdmissionRefusal:
    """The refusal every admission uses, read from the stores: a registered cancel first, then
    a run-ending code (M39 D5 and D7), on a failed step or already settled on a write's intent.
    The intent is written before its step fails, so a worker that dies between the two has
    still ended the run: a sibling's re-admission is refused from the intent alone."""
    from gawe.core.authority import RUN_ENDING
    from gawe.core.verification import READBACK_KIND

    def refused(run_id: str) -> str | None:
        run = runs.get(run_id)
        if run.cancel_requested_at is not None:
            return CANCELLED
        if run.plan is None:
            return None
        for planned in run.plan.steps:
            step = steps.get(run_id, planned.id)
            if step.status is StepStatus.FAILED and step.error in RUN_ENDING:
                return str(step.error)
        for job in jobs.for_run(run.tenant_id, run_id) if jobs is not None else ():
            result = job.result or {}
            if (
                job.kind == READBACK_KIND
                and job.plan_version == run.plan_version
                and result.get("outcome") == "not_dispatched"
                and result.get("code") in RUN_ENDING
            ):
                return str(result["code"])
        return None

    return refused


def run_key(run_id: str) -> str:
    """The one spelling of a run's id for its locks. Postgres reads `ABC…`, `abc…`, `{abc…}`
    and the unhyphenated form as one uuid, so every lock on a run, the gate's and the engine's
    own, is keyed by the canonical form; an id that isn't a uuid (the memory stores') as is."""
    try:
        return str(uuid.UUID(run_id))
    except ValueError:
        return run_id


class Held:
    """The runs this thread holds a gate for, so a nested acquire fails at once."""

    def __init__(self) -> None:
        self._local = threading.local()

    @contextmanager
    def entering(self, run_id: str) -> Iterator[None]:
        run_id = run_key(run_id)
        held: set[str] = self._local.__dict__.setdefault("runs", set())
        if run_id in held:
            raise GateReentryError(f"the cancel gate of run {run_id} is already held")
        held.add(run_id)
        try:
            yield
        finally:
            held.discard(run_id)


class _ReaderWriter:
    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.readers = 0
        self.writer = False
        self.writers_waiting = 0


class InMemoryCancelGate:
    """A reader-writer lock per run, for the in-memory stores. Like Postgres's lock queue, a
    new shared holder waits behind a waiting exclusive one, so a registration sent while an
    admission is open is next in, ahead of the pass's later admissions and its ending."""

    def __init__(self) -> None:
        self._locks: dict[str, _ReaderWriter] = {}
        self._guard = threading.Lock()
        self._held = Held()

    def _lock(self, run_id: str) -> _ReaderWriter:
        with self._guard:
            return self._locks.setdefault(run_key(run_id), _ReaderWriter())

    @contextmanager
    def shared(self, run_id: str) -> Iterator[None]:
        lock = self._lock(run_id)
        with self._held.entering(run_id):
            with lock.cond:
                lock.cond.wait_for(lambda: not lock.writer and lock.writers_waiting == 0)
                lock.readers += 1
            try:
                yield
            finally:
                with lock.cond:
                    lock.readers -= 1
                    lock.cond.notify_all()

    @contextmanager
    def exclusive(self, run_id: str) -> Iterator[None]:
        lock = self._lock(run_id)
        with self._held.entering(run_id):
            with lock.cond:
                lock.writers_waiting += 1
                try:
                    lock.cond.wait_for(lambda: not lock.writer and lock.readers == 0)
                finally:
                    lock.writers_waiting -= 1
                lock.writer = True
            try:
                yield
            finally:
                with lock.cond:
                    lock.writer = False
                    lock.cond.notify_all()

    def admitted(self, run_id: str, kind: AdmissionKind, **what: Any) -> None:
        return None


class _NoGate:
    """Admits everything: for an engine part built without a gate (unit tests)."""

    @contextmanager
    def shared(self, run_id: str) -> Iterator[None]:
        yield

    @contextmanager
    def exclusive(self, run_id: str) -> Iterator[None]:
        yield

    def admitted(self, run_id: str, kind: AdmissionKind, **what: Any) -> None:
        return None


NO_GATE: CancelGate = _NoGate()


def admit[T](
    gate: CancelGate,
    refused: AdmissionRefusal | None,
    run_id: str,
    kind: AdmissionKind,
    start: Callable[[], T],
    **what: Any,
) -> tuple[str | None, T | None]:
    """Admit new work: under the gate, shared, start it only if nothing refuses it. Returns
    (the reason, None) when refused, else (None, what `start` returned)."""
    with gate.shared(run_id):
        reason = refused(run_id) if refused is not None else None
        if reason is not None:
            return reason, None
        started = start()
        gate.admitted(run_id, kind, **what)
        return None, started


def cancel_outcome(run: Any) -> CancelOutcome:
    """What a registered cancel reports: `cancelled` only once the run is finished, terminal
    and its required bookkeeping done (`finalized_at`, D7's finished); `pending` until then."""
    from gawe.core.statemachine import RunStatus

    if run.status is RunStatus.CANCELLED and run.finalized_at is not None:
        return "cancelled"
    return "pending"


def step_state(
    status: StepStatus,
    *,
    write: bool,
    attempts: Sequence[ExecutionRecord],
    intent_result: Mapping[str, Any] | None = None,
) -> CancelState:
    """The table in this module's docstring: exactly one state per step."""
    if not attempts:
        return "stopped"
    if not write:
        if status is StepStatus.SUCCEEDED:
            return "completed_read"
        if status in _IN_FLIGHT:
            return "running"
        return "failed_read"
    if status is StepStatus.SUCCEEDED:
        return "confirmed"
    if status is StepStatus.VERIFICATION_BLOCKED:
        return "disputed"
    if status in {StepStatus.AWAITING_READBACK, StepStatus.VERIFICATION_UNKNOWN}:
        return "uncertain"
    closed = [a for a in attempts if a.status != "started"]
    if status in _IN_FLIGHT:
        if any(a.reached_target is not False for a in closed):
            return "uncertain"
        return "running"
    outcome = intent_result.get("outcome") if intent_result else None
    if outcome in _UNSENT_OUTCOMES:
        return "not_sent"
    if len(closed) == len(attempts) and all(a.reached_target is False for a in closed):
        return "not_sent"
    return "uncertain"
