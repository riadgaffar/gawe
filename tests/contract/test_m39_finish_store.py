"""M39 S7 (D7) on both backends: the runs to finish, the `run_finish` job's shape in the job
table, and the replay of a lost `approval.closed` event from a stored system closure."""

from datetime import timedelta
from typing import Any

from gawe.core.approvals import ApprovalService
from gawe.core.audit import AuditLog, InMemoryAuditStore
from gawe.core.canonical import canonical_json, sha256_hex
from gawe.core.maintenance import MaintenanceJob, MaintenanceStore
from gawe.core.runs import RunStore
from gawe.core.statemachine import RunStatus
from gawe.maintenance.run_finish import LIFETIME, run_finish_id
from tests.contract.conftest import ALICE, TENANT, Backend
from tests.contract.test_maintenance_store import jobs  # noqa: F401 - fixture
from tests.contract.test_run_store import make_run, store  # noqa: F401 - fixture
from tests.contract.test_store_contracts import T0, add_step, approval
from tests.helpers import signer


def test_unfinished_lists_registered_cancels_and_unfinalized_terminal_runs(
    store: RunStore,  # noqa: F811
) -> None:
    live, cancelling, ended, finished = (make_run(created_at=T0 + timedelta(i)) for i in range(4))
    for run in (live, cancelling, ended, finished):
        store.add(run)
    store.update(cancelling.run_id, cancel_requested_at=T0, cancel_requested_by=ALICE)
    for run in (ended, finished):
        store.transition(
            run.run_id, expected=RunStatus.CREATED, to=RunStatus.CANCELLED, completed_at=T0
        )
    store.update(finished.run_id, finalized_at=T0)
    ours = {r.run_id for r in (live, cancelling, ended, finished)}
    found = [r.run_id for r in store.unfinished(limit=10_000) if r.run_id in ours]
    assert found == [cancelling.run_id, ended.run_id]  # oldest first


def test_unfinished_pages_after_a_cursor(store: RunStore) -> None:  # noqa: F811
    """Review of S7: the sweep pages past runs that already have a job."""
    runs = [make_run(created_at=T0 + timedelta(seconds=i)) for i in range(5)]
    for run in runs:
        store.add(run)
        store.update(run.run_id, cancel_requested_at=T0, cancel_requested_by=ALICE)
    ours = {r.run_id for r in runs}

    def page(after: Any = None) -> list[str]:
        found = store.unfinished(limit=10_000, after=after)
        return [r.run_id for r in found if r.run_id in ours]

    assert page() == [r.run_id for r in runs]
    cursor = (runs[1].created_at, runs[1].run_id)
    assert page(cursor) == [r.run_id for r in runs[2:]]


def test_a_run_finish_job_names_its_run_and_nothing_else(
    jobs: MaintenanceStore,  # noqa: F811
    backend: Backend,
) -> None:
    job_id = run_finish_id(TENANT, backend.run_id)
    job = MaintenanceJob(
        job_id=job_id,
        kind="run_finish",
        tenant_id=TENANT,
        run_id=backend.run_id,
        plan_version=None,
        step_id=None,
        action_hash=None,
        operation_key=job_id,
        created_at=T0,
        deadline=T0 + LIFETIME,
        due_at=T0,
    )
    assert jobs.add(job) and not jobs.add(job)
    assert jobs.get(TENANT, job_id) == job
    assert [j.job_id for j in jobs.due(T0, limit=10_000) if j.job_id == job_id] == [job_id]
    done = MaintenanceJob(
        **{
            **job.model_dump(),
            "result": {"outcome": "finished", "code": None},
            "continued": True,
            "revision": 1,
        }
    )
    jobs.replace(done, expected_revision=0)
    assert jobs.get(TENANT, job_id) == done
    assert job_id not in {j.job_id for j in jobs.due(T0 + LIFETIME * 2, limit=10_000)}


def test_a_lost_closure_event_is_replayed_once_from_the_stored_closure(backend: Backend) -> None:
    add_step(backend)
    record = approval(backend)
    backend.approvals.add(record)
    backend.approvals.record_system_closure(
        record.approval_id, reason="run_cancelled", decided_at=T0 + timedelta(minutes=1)
    )  # a crash, then, before its event
    audit_store = InMemoryAuditStore()
    service: Any = ApprovalService(
        backend.approvals, signer(), AuditLog(audit_store), clock=lambda: T0
    )
    assert service.close_for_run(backend.run_id, reason="run_failed") == 0
    service.close_for_run(backend.run_id, reason="run_completed")
    events = [e for e in audit_store.events(backend.run_id) if e.type == "approval.closed"]
    assert len(events) == 1
    expected = {"approval_id": record.approval_id, "step_id": "s1", "reason": "run_cancelled"}
    assert events[0].payload_hash == sha256_hex(canonical_json(expected))
