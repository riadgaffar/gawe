"""M38 S1: the harness's generic parts, without a database (plan S1).

The causal record orders entries across threads; a barrier holds until released, fails at its
deadline instead of hanging, and can be aborted with `Crash`; the test-owned runner drops queued
jobs on stop, aborts a held job, refuses new work, and reports a job that won't exit.
"""

import threading
import time

import pytest
from tests.fixtures.temporal import HarnessFault
from tests.fixtures.temporal.barrier import Barrier, BarrierRegistry
from tests.fixtures.temporal.record import CausalRecord
from tests.fixtures.temporal.runner import RunnerStopped, TestRunner
from tests.flow import Crash

# -- the causal record ---------------------------------------------------------------------


def test_sequence_numbers_are_strictly_ordered_across_threads() -> None:
    record = CausalRecord()

    def write(n: int) -> None:
        for i in range(200):
            record.append("authority.changed", writer=n, i=i)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    seqs = [e.seq for e in record.entries()]
    assert seqs == list(range(1, 1601))
    # each writer's own entries keep the order it wrote them in
    for n in range(8):
        assert [e.data["i"] for e in record.entries(writer=n)] == list(range(200))


def test_an_unknown_entry_kind_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown"):
        CausalRecord().append("step.vanished")


# -- barriers ------------------------------------------------------------------------------


def _hold_in_thread(barrier: Barrier) -> tuple[threading.Thread, list[BaseException]]:
    errors: list[BaseException] = []

    def work() -> None:
        try:
            barrier.hold()
        except BaseException as exc:  # noqa: BLE001 - the test inspects it
            errors.append(exc)

    thread = threading.Thread(target=work)
    thread.start()
    return thread, errors


def test_a_barrier_holds_until_released() -> None:
    barrier = Barrier("b")
    thread, errors = _hold_in_thread(barrier)
    barrier.wait_reached(2)
    time.sleep(0.05)
    assert thread.is_alive() and barrier.reached and not barrier.done
    barrier.release()
    thread.join(2)
    assert not thread.is_alive() and errors == []


def test_an_unreached_barrier_fails_at_its_deadline_instead_of_hanging() -> None:
    barrier = Barrier("never", deadline=0.1)
    with pytest.raises(HarnessFault, match="never reached"):
        barrier.wait_reached()


def test_a_held_barrier_never_released_fails_the_worker_at_its_deadline() -> None:
    barrier = Barrier("forgotten", deadline=0.1)
    thread, errors = _hold_in_thread(barrier)
    thread.join(2)
    assert barrier.timed_out
    assert len(errors) == 1 and isinstance(errors[0], HarnessFault)


def test_abort_makes_the_held_call_raise_crash() -> None:
    barrier = Barrier("b")
    thread, errors = _hold_in_thread(barrier)
    barrier.wait_reached(2)
    barrier.abort()
    thread.join(2)
    assert len(errors) == 1 and isinstance(errors[0], Crash)
    assert not isinstance(errors[0], Exception)  # `except Exception` can't swallow it


def test_the_registry_aborts_only_what_is_still_pending() -> None:
    registry = BarrierRegistry()
    done, held, idle = registry.create("done"), registry.create("held"), registry.create("idle")
    done.release()
    thread, errors = _hold_in_thread(held)
    held.wait_reached(2)
    assert registry.abort_all() == ["held"]
    thread.join(2)
    assert isinstance(errors[0], Crash) and idle.done


# -- the runner ----------------------------------------------------------------------------


def test_queued_jobs_wait_for_release_and_are_dropped_on_stop() -> None:
    ran: list[int] = []
    runner = TestRunner(BarrierRegistry(), held=True)
    runner.submit(lambda: ran.append(1))
    runner.submit(lambda: ran.append(2))
    assert runner.queued == 2 and ran == []
    runner.stop()
    assert runner.dropped == 2 and ran == []


def test_released_jobs_run_on_threads_the_runner_owns() -> None:
    names: list[str] = []
    runner = TestRunner(BarrierRegistry(), held=True)
    runner.submit(lambda: names.append(threading.current_thread().name))
    assert runner.release() == 1
    runner.wait_idle(2)
    assert names == ["temporal-job-1"]


def test_stop_aborts_a_job_held_at_a_barrier_and_its_thread_exits() -> None:
    registry = BarrierRegistry()
    barrier = registry.create("in-tool")
    after: list[str] = []
    runner = TestRunner(registry)

    def job() -> None:
        barrier.hold()
        after.append("bookkeeping")  # a killed process never gets here

    runner.submit(job)
    barrier.wait_reached(2)
    assert runner.stop() == ["in-tool"]
    assert runner.alive == [] and runner.crashed == 1 and after == []


def test_no_submission_is_accepted_after_stop() -> None:
    runner = TestRunner(BarrierRegistry())
    runner.stop()
    with pytest.raises(RunnerStopped):
        runner.submit(lambda: None)


def test_a_job_that_will_not_exit_is_a_harness_fault() -> None:
    release = threading.Event()
    runner = TestRunner(BarrierRegistry())
    runner.submit(lambda: release.wait(5))  # ignores barriers: nothing can abort it
    try:
        with pytest.raises(HarnessFault, match="still alive"):
            runner.stop(timeout=0.1)
    finally:
        release.set()


def test_an_unexpected_job_error_is_raised_to_the_test() -> None:
    runner = TestRunner(BarrierRegistry())

    def boom() -> None:
        raise RuntimeError("engine bug")

    runner.submit(boom)
    with pytest.raises(RuntimeError, match="engine bug"):
        runner.wait_idle(2)
