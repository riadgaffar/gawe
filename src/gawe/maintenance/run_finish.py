"""The `run_finish` jobs (M39 D7): finish the runs nothing else will.

Two kinds of run need a clock, not a caller:
- a run with a **cancel registered** that isn't terminal. Whoever registered it may have
  crashed, or the step it waited on was left executing by a worker that died;
- a **terminal run without `finalized_at`**: a crash, or a required completion hook that
  failed or deferred, came between the terminal status and the mark.

Each is one job per run, by a fixed id from the tenant and the run (also its operation key), so
racing schedulers add it once; a scheduler reads the job by id first and adds it only if absent.
Its intent is fixed by the run: it starts at the cancel's registration, else the run's
completion, else its creation, and its deadline is a day later. The deadline only marks the job
overdue: the runner moves a run kind's job a full interval on every release, never clamping it
to the deadline, so an overdue job can't take every tick from newer work.

Each tick a run that is terminal with `finalized_at` set gives `finished` and the job is done.
Anything else is handed to the run's driver (`advance`, possibly on a background pool) and the
job comes back one interval later without a result: it is marked `finished` only once the mark
is seen, however late the driver runs.
"""

import contextlib
from collections.abc import Callable
from datetime import datetime, timedelta

from gawe.core.canonical import canonical_json, sha256_hex
from gawe.core.maintenance import JobConflictError, MaintenanceJob, MaintenanceStore
from gawe.core.runs import RunRecord, RunStore
from gawe.core.statemachine import RUN_TERMINAL

KIND = "run_finish"
DOMAIN = "gawe.run_finish.v1"
LIFETIME = timedelta(days=1)
DEFAULT_BATCH = 200


def run_finish_id(tenant_id: str, run_id: str) -> str:
    return sha256_hex(canonical_json({"domain": DOMAIN, "tenant_id": tenant_id, "run_id": run_id}))


def run_finish_job(run: RunRecord) -> MaintenanceJob:
    """Every field is fixed by the run, so any scheduler adds the same job once."""
    job_id = run_finish_id(run.tenant_id, run.run_id)
    start = run.cancel_requested_at or run.completed_at or run.created_at
    return MaintenanceJob(
        job_id=job_id,
        kind=KIND,
        tenant_id=run.tenant_id,
        run_id=run.run_id,
        plan_version=None,
        step_id=None,
        action_hash=None,
        operation_key=job_id,
        created_at=start,
        deadline=start + LIFETIME,
        due_at=start,
    )


def finished(run: RunRecord) -> bool:
    return run.status in RUN_TERMINAL and run.finalized_at is not None


class RunFinishJobs:
    kind = KIND

    def __init__(
        self,
        jobs: MaintenanceStore,
        runs: RunStore,
        drive: Callable[[str], object],
        *,
        batch: int = DEFAULT_BATCH,
    ) -> None:
        self._jobs, self._runs, self._drive, self._batch = jobs, runs, drive, batch

    def schedule(self, now: datetime) -> int:
        """Add a job for each run to finish that has none, at most a batch of new ones a pass.
        Pages past runs that already have a job, so they can't hide the rest. Returns how many
        were new."""
        added = 0
        after: tuple[datetime, str] | None = None
        while added < self._batch:
            page = self._runs.unfinished(limit=self._batch, after=after)
            for run in page:
                if added >= self._batch:
                    break
                job = run_finish_job(run)
                if self._jobs.get(job.tenant_id, job.job_id) is not None:
                    continue
                with contextlib.suppress(JobConflictError):  # a racing scheduler added it
                    added += self._jobs.add(job)
            if len(page) < self._batch:
                break
            after = (page[-1].created_at, page[-1].run_id)
        return added

    def overdue(self, now: datetime) -> int:
        """Runs still unfinished a day after they should have finished (their job's deadline),
        read from the runs, so a run whose job is missing counts too. Two heartbeats in a row
        above zero raise the alarm (the plan's S7 heartbeat)."""
        count, after = 0, None
        while True:
            page = self._runs.unfinished(limit=self._batch, after=after)
            count += sum(1 for run in page if run_finish_job(run).deadline <= now)
            if len(page) < self._batch:
                return count
            after = (page[-1].created_at, page[-1].run_id)

    def process(self, job: MaintenanceJob) -> str:
        assert job.run_id is not None
        if finished(self._runs.get(job.run_id)):
            changed = MaintenanceJob(
                **{
                    **job.model_dump(),
                    "result": {"outcome": "finished", "code": None},
                    "continued": True,
                    "lease_owner": None,
                    "lease_until": None,
                    "revision": job.revision + 1,
                }
            )
            self._jobs.replace(changed, expected_revision=job.revision)
            return "finished"
        self._drive(job.run_id)  # the runner moves the job one interval on, without a result
        return "submitted"
