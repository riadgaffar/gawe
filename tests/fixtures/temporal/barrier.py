"""Generic barriers (design D2): a named point that holds the calling thread until released.

The worker thread calls `hold()`. The test waits until the barrier is reached, asserts what's
persisted, changes authority, then calls `release()`. `abort()` makes the held call raise
`Crash`, a `BaseException`, so the worker leaves mid-call without the bookkeeping an `Exception`
would trigger, the way a killed process would. Every wait has a deadline, so a scenario fails
instead of hanging. S2 builds the boundary-specific barriers on top of this.
"""

import threading

from tests.fixtures.temporal import HarnessFault
from tests.flow import Crash

DEFAULT_DEADLINE = 10.0


class Barrier:
    def __init__(self, name: str, *, deadline: float = DEFAULT_DEADLINE) -> None:
        self.name = name
        self.deadline = deadline
        self._reached = threading.Event()
        self._released = threading.Event()
        self._aborted = False
        self.timed_out = False

    @property
    def reached(self) -> bool:
        return self._reached.is_set()

    @property
    def aborted(self) -> bool:
        return self._aborted

    @property
    def done(self) -> bool:
        return self._released.is_set()

    # -- the worker's side --------------------------------------------------------------

    def hold(self) -> None:
        self._reached.set()
        if not self._released.wait(self.deadline):
            self.timed_out = True
            raise HarnessFault(f"barrier {self.name!r} was never released")
        if self._aborted:
            raise Crash(f"aborted at {self.name}")

    # -- the test's side ----------------------------------------------------------------

    def wait_reached(self, timeout: float | None = None) -> None:
        if not self._reached.wait(self.deadline if timeout is None else timeout):
            raise HarnessFault(f"barrier {self.name!r} was never reached")

    def release(self) -> None:
        self._released.set()

    def abort(self) -> None:
        self._aborted = True
        self._released.set()


class BarrierRegistry:
    """Every barrier in one scenario, so a restart can abort whichever holds the active job."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._barriers: list[Barrier] = []

    def create(self, name: str, *, deadline: float = DEFAULT_DEADLINE) -> Barrier:
        barrier = Barrier(name, deadline=deadline)
        with self._lock:
            self._barriers.append(barrier)
        return barrier

    def snapshot(self) -> list[dict[str, object]]:
        """Each barrier's state, for the evidence a failed scenario keeps."""
        with self._lock:
            barriers = list(self._barriers)
        return [
            {
                "name": b.name,
                "deadline": b.deadline,
                "reached": b.reached,
                "released": b.done,
                "aborted": b.aborted,
                "timed_out": b.timed_out,
            }
            for b in barriers
        ]

    def abort_all(self) -> list[str]:
        """Abort every barrier not yet released; returns the names of those a thread held."""
        with self._lock:
            pending = [b for b in self._barriers if not b.done]
        held = [b.name for b in pending if b.reached]
        for barrier in pending:
            barrier.abort()
        return held
