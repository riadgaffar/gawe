"""`TestRunner`: the test-owned background (design D1).

`ThreadBackground` can't do a clean restart: its pool threads outlive a crashed task, and its
`shutdown(cancel_futures=False)` runs queued jobs first. `TestRunner` runs each job on a thread
it starts and owns. In held mode it queues jobs until the test releases them (the design's
"held after approval"). `stop()` is the first half of a restart: stop submissions, drop queued
jobs, abort the active job through the barrier registry, wait for it, then join and check every
thread it started.
"""

import threading
from collections.abc import Callable

from tests.fixtures.temporal import HarnessFault
from tests.fixtures.temporal.barrier import BarrierRegistry
from tests.flow import Crash

DEFAULT_DEADLINE = 10.0


class RunnerStopped(Exception):
    """A job was submitted to a runner whose process has been stopped."""


class TestRunner:
    __test__ = False  # not a pytest class

    def __init__(self, barriers: BarrierRegistry, *, held: bool = False) -> None:
        self.barriers = barriers
        self.held = held
        self._lock = threading.Lock()
        self._queue: list[Callable[[], object]] = []
        self._threads: list[threading.Thread] = []
        self._stopped = False
        self.dropped = 0
        self.crashed = 0
        self.errors: list[BaseException] = []

    # -- Background ---------------------------------------------------------------------

    def submit(self, job: Callable[[], object]) -> None:
        with self._lock:
            if self._stopped:
                raise RunnerStopped("this process has been stopped")
            if self.held:
                self._queue.append(job)
                return
        self._start(job)

    # -- the test's controls ------------------------------------------------------------

    @property
    def queued(self) -> int:
        with self._lock:
            return len(self._queue)

    def release(self) -> int:
        """Run every queued job (each on its own thread); returns how many."""
        with self._lock:
            jobs, self._queue = self._queue, []
        for job in jobs:
            self._start(job)
        return len(jobs)

    def wait_idle(self, timeout: float = DEFAULT_DEADLINE) -> None:
        """Wait for every job started so far to finish; a job still running is a harness fault."""
        for thread in self._snapshot():
            thread.join(timeout)
            if thread.is_alive():
                raise HarnessFault(f"job thread {thread.name} still running after {timeout}s")
        self.raise_errors()

    def raise_errors(self) -> None:
        """Re-raise the first unexpected error a job ended with (a `Crash` is expected)."""
        with self._lock:
            errors = list(self.errors)
        if errors:
            raise errors[0]

    def stop(self, timeout: float = DEFAULT_DEADLINE) -> list[str]:
        """Stop this process's background work for good. Returns the barriers that held a job."""
        with self._lock:
            self._stopped = True
            self.dropped += len(self._queue)
            self._queue = []
        held = self.barriers.abort_all()
        for thread in self._snapshot():
            thread.join(timeout)
        alive = [t.name for t in self._snapshot() if t.is_alive()]
        if alive:
            raise HarnessFault(f"threads still alive after stop: {alive}")
        return held

    @property
    def alive(self) -> list[str]:
        return [t.name for t in self._snapshot() if t.is_alive()]

    # -- internals ----------------------------------------------------------------------

    def _snapshot(self) -> list[threading.Thread]:
        with self._lock:
            return list(self._threads)

    def _start(self, job: Callable[[], object]) -> None:
        thread = threading.Thread(target=self._guard, args=(job,), daemon=True)
        with self._lock:
            thread.name = f"temporal-job-{len(self._threads) + 1}"
            self._threads.append(thread)
        thread.start()

    def _guard(self, job: Callable[[], object]) -> None:
        try:
            job()
        except Crash:
            with self._lock:
                self.crashed += 1
        except BaseException as exc:  # noqa: BLE001 - surfaced through raise_errors
            with self._lock:
                self.errors.append(exc)
