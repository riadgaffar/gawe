"""Governed changes are checked when they're applied, fenced against stale workers (M39 D6).

The two governed tools, `gawe.people.apply` and `gawe.settings.apply`, change GAWE's own
records. Each applies in one transaction that takes the tenant lock, then the write intent's
lock, then reads the clock, and applies only if:

- the **fence** holds: the intent still has the caller's lease owner, no result, isn't continued,
  is for the caller's generation and action hash, and its lease and deadline haven't passed by
  that time. Otherwise `dispatch_fenced`, an ownership conflict: the worker exits and records
  nothing, and the intent's owner settles it;
- the **proposer** still holds `admin` and is active (`proposer_lost`, the run ends), and the
  **approver** of the latest request still holds its role (`approver_lost` for settings, asked
  again; `approval_void` for people, terminal).

A refusal rolls back, so nothing was applied. If the worker crashes before recording it,
recovery takes the intent over, then reads under the tenant lock: a change still proposed is
proof it wasn't applied (`not_applied`), written as evidence that can't change. Then the checks
run on fresh reads and the result is written once (`VerificationResolver`).

This is sound only because GAWE owns the target, its lock and the intent's row.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from gawe.core.maintenance import MaintenanceJob

DISPATCH_FENCED = "dispatch_fenced"
FENCE_REQUIRED = "fence_required"
NOT_APPLIED = "not_applied"  # a read-back's code: still proposed, read under the tenant lock
GOVERNED_NOT_APPLIED = "governed_not_applied"  # not applied, and both people still hold
GOVERNED_TOOLS = frozenset({"gawe.people.apply", "gawe.settings.apply"})


@dataclass(frozen=True)
class Fence:
    """What the tool call carries so the apply can check its intent inside its transaction."""

    job_id: str
    lease_owner: str
    generation: int
    action_hash: str


class FencedError(Exception):
    """The fence failed: the caller no longer owns the intent, or it's past its lease or
    deadline. Nothing was applied."""

    code = DISPATCH_FENCED


def generation_of(job: MaintenanceJob) -> int:
    return int(job.payload.get("generation", 0))


def fence_holds(job: MaintenanceJob | None, fence: Fence, now: datetime) -> bool:
    """Checked with the intent's row locked and `now` read after the locks are held."""
    return (
        job is not None
        and job.job_id == fence.job_id
        and job.lease_owner == fence.lease_owner
        and job.lease_until is not None
        and job.lease_until > now
        and now < job.deadline
        and job.result is None
        and not job.continued
        and job.action_hash == fence.action_hash
        and generation_of(job) == fence.generation
    )


# What the settings apply asks, inside its locks: a refusal code or None, and who approved.
Authorize = Callable[[], tuple[str | None, str]]
