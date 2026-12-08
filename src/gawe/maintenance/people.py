"""The sweep's `people_changes` jobs (M33 D7): settle the people changes no run drives.

Three cases need a clock, not a run:
- an **orphan**: a change older than five minutes whose run was never created (a crash between
  writing the change and starting its run), or an immediate change never applied. Cancelled;
- an **approval that expired** while its run waited. Nothing drives the run then, so the sweep
  drives it: its step fails `approval_expired` and `finished` settles the change `expired`;
- a **run that ended** but left its change open (`finished` missed). Settled from the run.

Each case is one tenant-scoped job, by a fixed id from the change and the case, so racing
sweeps add it once and a change that needs nothing adds no rows. The overdue count is the open
changes whose approval expired more than two intervals ago: with a running sweep it stays zero,
so a stopped one shows.
"""

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from gawe.api.people_runs import ORPHAN_AGE, PeopleRuns
from gawe.auth.people_changes import Attention
from gawe.core.canonical import canonical_json, sha256_hex
from gawe.core.maintenance import MaintenanceJob, MaintenanceStore
from gawe.core.runs import RunNotFoundError, RunStore

KIND = "people_changes"
DOMAIN = "gawe.people_changes.v1"


def people_job(item: Attention) -> MaintenanceJob:
    """Every field is fixed by the change and the case, so any sweep adds the same job once."""
    return MaintenanceJob(
        job_id=sha256_hex(
            canonical_json({"domain": DOMAIN, "change_id": item.change_id, "reason": item.reason})
        ),
        kind=KIND,
        tenant_id=item.tenant_id,
        run_id=None,
        plan_version=None,
        step_id=None,
        action_hash=None,
        operation_key=f"people_changes:{item.reason}:{item.change_id}",
        created_at=item.created_at,
        deadline=item.created_at + timedelta(days=30),
        due_at=item.created_at,
        payload={"change_id": item.change_id, "reason": item.reason},
    )


class PeopleChangeJobs:
    kind = KIND

    def __init__(
        self,
        people: PeopleRuns,
        jobs: MaintenanceStore,
        runs: RunStore,
        drive: Callable[[str], object],
        *,
        clock: Callable[[], datetime],
        interval: timedelta,
        orphan_age: timedelta = ORPHAN_AGE,
    ) -> None:
        self._people, self._jobs, self._runs, self._drive = people, jobs, runs, drive
        self._clock, self._interval, self._orphan_age = clock, interval, orphan_age

    def schedule(self, now: datetime) -> int:
        return sum(self._jobs.add(people_job(item)) for item in self._attention(now))

    def overdue(self, now: datetime) -> int:
        return self._people.store.overdue(now - 2 * self._interval)

    def _attention(self, now: datetime) -> Sequence[Attention]:
        return self._people.store.attention(now, orphan_before=now - self._orphan_age)

    def process(self, job: MaintenanceJob) -> str:
        change = self._people.store.get(job.tenant_id, str(job.payload["change_id"]))
        if change is None or change.state != "proposed":
            return self._done(job, "skipped")
        reason = str(job.payload["reason"])
        if reason == "orphan":
            try:
                if change.run_id is not None:
                    self._runs.get(change.run_id)
                    return self._done(job, "skipped")  # the run exists after all
            except RunNotFoundError:
                pass
            self._people.settle_orphan(change)
            return self._done(job, "done")
        assert change.run_id is not None
        run = self._runs.get(change.run_id)
        if reason == "expired":
            self._drive(run.run_id)  # the step fails approval_expired; finished settles it
            run = self._runs.get(run.run_id)
        self._people.finished(run)
        settled = self._people.store.get(job.tenant_id, change.id)
        if settled is not None and settled.state == "proposed":
            # Not settled yet (the run is being driven in the background): the runner moves the
            # job back one interval and the next tick looks again.
            return "pending_continuation"
        return self._done(job, "done")

    def run_once(self) -> int:
        """Startup recovery: the same pass, once, without the job table. Returns how many
        changes it acted on."""
        now = self._clock()
        acted = 0
        for item in self._attention(now):
            job = people_job(item)
            try:
                self.process(job)
                acted += 1
            except Exception:  # noqa: BLE001 - the sweep retries; startup must not fail
                continue
        return acted

    def _done(self, job: MaintenanceJob, outcome: str) -> str:
        if job.lease_owner is None:  # startup recovery: not a stored job
            return outcome
        changed = MaintenanceJob(
            **{
                **job.model_dump(),
                "result": {"outcome": outcome, "code": str(job.payload["reason"])},
                "continued": True,
                "revision": job.revision + 1,
            }
        )
        self._jobs.replace(changed, expected_revision=job.revision)
        return outcome
