"""A run's write intent with its lease held, for calling a governed apply directly (M39 D6).

`SettingsVersionStore.activate` and `PostgresPeopleChanges.apply` take the intent's fence and
apply only while it holds. Tests that call them outside the executor create the intent here.
"""

from datetime import datetime, timedelta

from gawe.core.governed import Fence
from gawe.core.maintenance import MaintenanceJob, MaintenanceStore
from gawe.core.readback import generation_payload, job_identity, operation_identity
from gawe.core.verification import READBACK_KIND

OWNER = "fixture-owner"
ACTION = "c" * 64


def fenced_intent(
    jobs: MaintenanceStore,
    *,
    tenant_id: str,
    run_id: str,
    now: datetime,
    step_id: str = "apply",
    action_hash: str = ACTION,
    tool: str = "gawe.settings.apply",
    generation: int = 0,
    lease: timedelta = timedelta(seconds=30),
    deadline: timedelta = timedelta(hours=1),
) -> Fence:
    """Adds the intent (once) with `OWNER` holding its lease from `now`; returns its fence."""
    key = operation_identity(action_hash, 1, generation)
    job_id = job_identity(tenant_id, run_id, 1, step_id, action_hash, key)
    jobs.add(
        MaintenanceJob(
            job_id=job_id,
            kind=READBACK_KIND,
            tenant_id=tenant_id,
            run_id=run_id,
            plan_version=1,
            step_id=step_id,
            action_hash=action_hash,
            operation_key=key,
            created_at=now,
            deadline=now + deadline,
            due_at=now,
            payload=generation_payload(tool, "1.0.0", generation),
            lease_owner=OWNER,
            lease_until=now + lease,
        )
    )
    return Fence(job_id, OWNER, generation, action_hash)


def approved_by(who: str) -> "tuple[None, str]":
    """An `authorize` that finds both people holding and names the approver."""
    return None, who
