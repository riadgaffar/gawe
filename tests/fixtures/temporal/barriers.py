"""The boundary barriers (design D2), built on S1's generic `Barrier`.

A scenario arms a barrier for one step (and optionally one run, or one attempt); the
instrumentation (`instrument.py`) asks `Points.hold(kind, ...)` at each boundary, and the first
armed barrier that matches holds the worker there. Each barrier fires once.

- `before_decision(step)`: after the step's transition into READY commits, before policy inputs
  are read;
- `during_failed_attempt(step, n)`: inside attempt `n`'s tool call, then it raises a pre-dispatch
  `TransientConnectorError`;
- `before_invoke(step)`: at the tool's entry; on release, `target.invoked` then the real call;
- `inside_target(step)`: after the mock target recorded the effect, before it replies;
- `before_readback(step)`: at the read-back adapter's entry.

"Held after approval" isn't a wrapper: `approve_and_hold` decides with the runner in held mode,
so the approval's kick waits in the queue with nothing in the executor run yet.
"""

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from tests.fixtures.temporal.barrier import DEFAULT_DEADLINE, Barrier, BarrierRegistry

if TYPE_CHECKING:
    from tests.fixtures.temporal.app import TemporalApp

KINDS = frozenset(
    {
        "before_decision",
        "during_failed_attempt",
        "before_invoke",
        "inside_target",
        "before_readback",
    }
)


@dataclass
class _Armed:
    kind: str
    step: str
    run: str | None
    attempt: int | None
    barrier: Barrier
    fired: bool = False


class Points:
    """The barriers armed in one scenario."""

    def __init__(self, registry: BarrierRegistry) -> None:
        self.registry = registry
        self._lock = threading.Lock()
        self._armed: list[_Armed] = []

    def arm(
        self,
        kind: str,
        step: str,
        *,
        run: str | None = None,
        attempt: int | None = None,
        deadline: float = DEFAULT_DEADLINE,
    ) -> Barrier:
        if kind not in KINDS:
            raise ValueError(f"unknown barrier {kind!r}")
        label = f"{kind}({step}{'' if attempt is None else f', {attempt}'})"
        barrier = self.registry.create(label, deadline=deadline)
        with self._lock:
            self._armed.append(_Armed(kind, step, run, attempt, barrier))
        return barrier

    def before_decision(self, step: str, **kw: Any) -> Barrier:
        return self.arm("before_decision", step, **kw)

    def during_failed_attempt(self, step: str, n: int, **kw: Any) -> Barrier:
        return self.arm("during_failed_attempt", step, attempt=n, **kw)

    def before_invoke(self, step: str, **kw: Any) -> Barrier:
        return self.arm("before_invoke", step, **kw)

    def inside_target(self, step: str, **kw: Any) -> Barrier:
        return self.arm("inside_target", step, **kw)

    def before_readback(self, step: str, **kw: Any) -> Barrier:
        return self.arm("before_readback", step, **kw)

    def take(
        self, kind: str, *, step: str | None, run: str | None, attempt: int | None = None
    ) -> Barrier | None:
        """The first armed, unfired barrier this boundary matches, marked fired."""
        with self._lock:
            for a in self._armed:
                if a.fired or a.kind != kind or a.step != step:
                    continue
                if a.run is not None and a.run != run:
                    continue
                if a.attempt is not None and a.attempt != attempt:
                    continue
                a.fired = True
                return a.barrier
        return None

    def hold(
        self, kind: str, *, step: str | None, run: str | None, attempt: int | None = None
    ) -> bool:
        """Hold the calling thread at a matching barrier, if one is armed; True if it held."""
        barrier = self.take(kind, step=step, run=run, attempt=attempt)
        if barrier is None:
            return False
        barrier.hold()
        return True


def approve_and_hold(app: "TemporalApp", approver: str, item: Any) -> Any:
    """Decide with the runner held, so the approval commits and its kick waits: nothing in the
    executor has run. `release_held(app)` lets it go."""
    app.settle()
    app.runner.held = True
    before = app.runner.queued
    response = app.decide(approver, item)
    assert response.status_code == 200, response.text
    assert app.runner.queued == before + 1, "the approval queued no kick"
    return response


def release_held(app: "TemporalApp") -> int:
    app.runner.held = False
    return app.runner.release()
