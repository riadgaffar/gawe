"""Human approvals, bound to the exact action.

Rules enforced here (and, for the last two, again by database constraints):

* An approval is requested only from a validly signed `needs_approval` policy decision, and
  carries that decision's `action_hash` and approver role.
* The approver must echo the `action_hash` they were shown; a mismatch means they approved
  something other than what will run, so the decision is refused.
* The requester can never decide their own request (separation of duties).
* The approver must hold the role the decision names.
* Approvals expire. An approval cannot be decided after `expires_at`, and an approved action
  must start executing before it too. Resuming an already-started execution is exempt.
* At most one open approval per step, and each approval is decided at most once.

Refused attempts are written to the audit log (who tried, which rule stopped them), because a
refused self-approval is exactly the sort of event an audit reader wants to see.
"""

import hmac
import threading
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol
from uuid import uuid4

from pydantic import Field, model_validator

from gawe.core.audit import AuditLog
from gawe.core.cancel import NO_GATE, CancelGate
from gawe.core.canonical import canonical_json, sha256_hex
from gawe.core.models import FrozenModel, PolicyDecision
from gawe.core.policy.signing import PolicySigner

DEFAULT_TTL = timedelta(hours=24)


class ApprovalError(Exception):
    """Base class for approval failures."""


class ApprovalNotFoundError(ApprovalError):
    pass


class ApprovalAlreadyOpenError(ApprovalError):
    pass


class ApprovalAlreadyDecidedError(ApprovalError):
    pass


class ApprovalExpiredError(ApprovalError):
    pass


class SeparationOfDutiesError(ApprovalError):
    pass


class ApproverNotAuthorizedError(ApprovalError):
    pass


class ActionHashMismatchError(ApprovalError):
    pass


class ApprovalNotVoidableError(ApprovalError):
    """Only an approval is voided, and once, for one reason (M39 D3)."""


class RunFinishedError(ApprovalError):
    """The approval's run has ended or has a cancel registered: nobody can decide it (M39 D7)."""


class ApprovalNotGrantedError(ApprovalError):
    """There is no usable approval for this exact action."""


ApprovalState = Literal["none", "pending", "expired", "approved", "rejected", "voided"]


@dataclass(frozen=True)
class Principal:
    user_id: str
    roles: frozenset[str]


Decision = Literal["approved", "rejected"]
VoidReason = Literal["approver_lost", "ambiguous_order"]


class ApprovalRecord(FrozenModel):
    approval_id: str
    run_id: str
    step_id: str
    action_hash: str
    approver_role: str
    requested_by: str
    requested_at: datetime
    expires_at: datetime
    preparation: dict[str, Any] = Field(default_factory=dict)
    resolved_args: dict[str, Any] = Field(default_factory=dict)
    decided_by: str | None = None
    decision: Decision | None = None
    comment: str | None = None
    decided_at: datetime | None = None
    # M39 D3: the request's place among its step's requests, assigned by the store when it is
    # added (one more than the step's highest; any value on the added record is replaced) and
    # never changed. None only before it is added.
    request_seq: int | None = Field(default=None, ge=1)
    # M39 D3: an approval voided after it was decided (`approver_lost`, or `ambiguous_order` from
    # migration 0019) never authorizes again. Set once, only on an approval.
    voided_at: datetime | None = None
    void_reason: VoidReason | None = None

    @model_validator(mode="after")
    def _consistent(self) -> "ApprovalRecord":
        if self.expires_at <= self.requested_at:
            raise ValueError("expires_at must be after requested_at")
        decided = (self.decision, self.decided_by, self.decided_at)
        if any(x is None for x in decided) and not all(x is None for x in decided):
            raise ValueError("decision, decided_by and decided_at must be set together")
        if self.decided_by is not None and self.decided_by == self.requested_by:
            raise ValueError("the requester cannot decide their own approval")
        if (self.voided_at is None) != (self.void_reason is None):
            raise ValueError("voided_at and void_reason must be set together")
        if self.voided_at is not None and self.decision != "approved":
            raise ValueError("only an approval can be voided")
        return self

    @property
    def is_open(self) -> bool:
        return self.decision is None


@dataclass(frozen=True)
class ApprovedCall:
    """An approved approval with the tool version its step ran under."""

    record: ApprovalRecord
    tool_version: str


# (tenant id, tool name, tool version) of an approval's run and step, or None when unknown.
Describe = Callable[[ApprovalRecord], tuple[str, str, str] | None]
# Whether a run can still take a person's decision: not terminal, no cancel registered (D7).
RunOpen = Callable[[str], bool]


class ApprovalStore(Protocol):
    def add(self, record: ApprovalRecord) -> None:
        """Raises ApprovalAlreadyOpenError if the step already has an open approval."""
        ...

    def get(self, approval_id: str) -> ApprovalRecord: ...

    def for_step(self, run_id: str, step_id: str) -> list[ApprovalRecord]: ...

    def for_run(self, run_id: str) -> list[ApprovalRecord]:
        """Every approval of the run's steps, ordered by step id then request time (M34). Grouped
        by step, the same records `for_step` returns for each step."""
        ...

    def open_approvals(self) -> list[ApprovalRecord]: ...

    def void(self, approval_id: str, *, reason: VoidReason, voided_at: datetime) -> ApprovalRecord:
        """Void an approval (M39 D3). Voiding it again for the same reason returns it unchanged;
        anything else that isn't an unvoided approval raises ApprovalNotVoidableError."""
        ...

    def latest_approved(
        self,
        *,
        tenant_id: str,
        tool: str,
        exclude_id: str,
        decided_before: datetime | None,
    ) -> ApprovedCall | None:
        """The most recently decided approved approval for `tool` in the tenant, other than
        `exclude_id` and decided before `decided_before` (when given)."""
        ...

    def record_decision(
        self,
        approval_id: str,
        *,
        decided_by: str,
        decision: Decision,
        comment: str | None,
        decided_at: datetime,
    ) -> ApprovalRecord:
        """A person's decision on an open approval, exactly once (ApprovalAlreadyDecidedError
        otherwise), and only while its run isn't terminal and has no cancel registered
        (RunFinishedError otherwise), checked in the write itself (M39 D7)."""
        ...

    def record_system_closure(
        self, approval_id: str, *, reason: str, decided_at: datetime
    ) -> ApprovalRecord:
        """GAWE closes an open approval: rejected by the system, the reason as its comment.
        Needs only that the approval is still undecided, so closing after a cancel or for a
        run that has ended is never blocked by the conditions on people."""
        ...


class InMemoryApprovalStore:
    """Atomic, like the database: one open approval per step, each decided once."""

    def __init__(self, describe: Describe | None = None, run_open: RunOpen | None = None) -> None:
        self._records: dict[str, ApprovalRecord] = {}
        self._lock = threading.Lock()
        # Runs and steps live in other stores; without them no earlier call can be found.
        self._describe = describe
        # Without the run store, every run reads as open.
        self.run_open = run_open

    def add(self, record: ApprovalRecord) -> None:
        if record.voided_at is not None:
            raise ValueError("an approval is voided after it is decided")
        with self._lock:
            highest = 0
            for existing in self._records.values():
                same_step = (existing.run_id, existing.step_id) == (record.run_id, record.step_id)
                if same_step and existing.is_open:
                    raise ApprovalAlreadyOpenError(
                        f"step {record.step_id} already has an open approval"
                    )
                if same_step:
                    highest = max(highest, existing.request_seq or 0)
            self._records[record.approval_id] = record.model_copy(
                update={"request_seq": highest + 1}
            )

    def get(self, approval_id: str) -> ApprovalRecord:
        with self._lock:
            try:
                return self._records[approval_id]
            except KeyError:
                raise ApprovalNotFoundError(f"no approval {approval_id}") from None

    def for_step(self, run_id: str, step_id: str) -> list[ApprovalRecord]:
        with self._lock:
            found = [
                r for r in self._records.values() if (r.run_id, r.step_id) == (run_id, step_id)
            ]
        return sorted(found, key=request_order)

    def for_run(self, run_id: str) -> list[ApprovalRecord]:
        with self._lock:
            found = [r for r in self._records.values() if r.run_id == run_id]
        return sorted(found, key=lambda r: (r.step_id, request_order(r)))

    def void(self, approval_id: str, *, reason: VoidReason, voided_at: datetime) -> ApprovalRecord:
        with self._lock:
            try:
                current = self._records[approval_id]
            except KeyError:
                raise ApprovalNotFoundError(f"no approval {approval_id}") from None
            voided = check_voidable(current, reason)
            if voided is not None:
                return voided
            changed = current.model_copy(update={"voided_at": voided_at, "void_reason": reason})
            self._records[approval_id] = changed
            return changed

    def open_approvals(self) -> list[ApprovalRecord]:
        with self._lock:
            return [r for r in self._records.values() if r.is_open]

    def latest_approved(
        self,
        *,
        tenant_id: str,
        tool: str,
        exclude_id: str,
        decided_before: datetime | None,
    ) -> ApprovedCall | None:
        if self._describe is None:
            return None
        with self._lock:
            approved = [
                r
                for r in self._records.values()
                if r.decision == "approved"
                and r.voided_at is None
                and r.approval_id != exclude_id
                and r.decided_at is not None
                and (decided_before is None or r.decided_at < decided_before)
            ]
        best: ApprovedCall | None = None
        for record in sorted(approved, key=lambda r: r.decided_at or r.requested_at):
            described = self._describe(record)
            if described is not None and described[:2] == (tenant_id, tool):
                best = ApprovedCall(record, described[2])
        return best

    def record_decision(
        self,
        approval_id: str,
        *,
        decided_by: str,
        decision: Decision,
        comment: str | None,
        decided_at: datetime,
    ) -> ApprovalRecord:
        with self._lock:
            try:
                current = self._records[approval_id]
            except KeyError:
                raise ApprovalNotFoundError(f"no approval {approval_id}") from None
            if not current.is_open:
                raise ApprovalAlreadyDecidedError(f"approval {approval_id} was already decided")
            if decided_by == SYSTEM_ACTOR:
                raise ValueError("GAWE closes an approval with record_system_closure")
            decided = self._decided(current, decided_by, decision, comment, decided_at)
            if self.run_open is not None and not self.run_open(current.run_id):
                raise RunFinishedError(f"the run of approval {approval_id} has finished")
            self._records[approval_id] = decided
            return decided

    def record_system_closure(
        self, approval_id: str, *, reason: str, decided_at: datetime
    ) -> ApprovalRecord:
        with self._lock:
            try:
                current = self._records[approval_id]
            except KeyError:
                raise ApprovalNotFoundError(f"no approval {approval_id}") from None
            if not current.is_open:
                raise ApprovalAlreadyDecidedError(f"approval {approval_id} was already decided")
            decided = self._decided(current, SYSTEM_ACTOR, "rejected", reason, decided_at)
            self._records[approval_id] = decided
            return decided

    @staticmethod
    def _decided(
        current: ApprovalRecord,
        decided_by: str,
        decision: Decision,
        comment: str | None,
        decided_at: datetime,
    ) -> ApprovalRecord:
        return ApprovalRecord(
            **{
                **current.model_dump(),
                "decided_by": decided_by,
                "decision": decision,
                "comment": comment,
                "decided_at": decided_at,
            }
        )


SYSTEM_ACTOR = "gawe.system"


@dataclass(frozen=True)
class ApprovalStatus:
    state: ApprovalState
    record: ApprovalRecord | None = None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def request_order(record: ApprovalRecord) -> tuple[int, datetime]:
    """A step's requests in the order they were made (M39 D3): `request_seq`, the only order.
    The request time only breaks ties for a record no store has numbered yet."""
    return (record.request_seq or 0, record.requested_at)


def check_voidable(record: ApprovalRecord, reason: VoidReason) -> ApprovalRecord | None:
    """Both stores' rule for voiding: the record itself if it is already voided for this reason,
    None if it can be voided now, ApprovalNotVoidableError otherwise."""
    if record.voided_at is not None:
        if record.void_reason == reason:
            return record
        raise ApprovalNotVoidableError(
            f"approval {record.approval_id} was already voided ({record.void_reason})"
        )
    if record.decision != "approved":
        raise ApprovalNotVoidableError(f"approval {record.approval_id} isn't an approval")
    return None


def latest_request(records: Sequence[ApprovalRecord], action_hash: str) -> ApprovalRecord | None:
    """The latest request for exactly this action among a step's approvals, decided or not."""
    matching = [r for r in records if _same(r.action_hash, action_hash)]
    return max(matching, key=request_order) if matching else None


def step_decision(
    records: Sequence[ApprovalRecord], action_hash: str | None
) -> ApprovalRecord | None:
    """The decision that counts for a step now (M34): its latest request for the step's current
    action, if decided. An older request, even for the same action, never counts once a newer one
    is open, and a superseded snapshot (another hash) never counts."""
    if action_hash is None:
        return None
    latest = latest_request(records, action_hash)
    return latest if latest is not None and latest.decision is not None else None


class ApprovalService:
    def __init__(
        self,
        store: ApprovalStore,
        signer: PolicySigner,
        audit: AuditLog,
        *,
        clock: Callable[[], datetime] = _utc_now,
        default_ttl: timedelta = DEFAULT_TTL,
        subjects: Sequence[Callable[[ApprovalRecord], str | None]] = (),
        gate: CancelGate = NO_GATE,
    ) -> None:
        if default_ttl <= timedelta(0):
            raise ValueError("default_ttl must be positive")
        self._store = store
        self._signer = signer
        self._audit = audit
        self._clock = clock
        self._default_ttl = default_ttl
        # M33 D3: who an approval would change (a people change's subject). They can't decide it.
        self._subjects = list(subjects)
        # M39 D7: a person's decision is written under the run's cancel gate, shared.
        self._gate = gate

    def add_subjects(self, subjects: Callable[[ApprovalRecord], str | None]) -> None:
        self._subjects.append(subjects)

    def subject_of(self, record: ApprovalRecord) -> str | None:
        for find in self._subjects:
            subject = find(record)
            if subject is not None:
                return subject
        return None

    def request(
        self,
        *,
        run_id: str,
        decision: PolicyDecision,
        requested_by: str,
        ttl: timedelta | None = None,
        preparation: Mapping[str, Any] | None = None,
        resolved_args: Mapping[str, Any] | None = None,
    ) -> ApprovalRecord:
        """Open an approval for a signed needs_approval decision."""
        if not self._signer.verify(decision):
            raise ApprovalError("policy decision signature is invalid")
        if decision.outcome != "needs_approval" or not decision.approver_role:
            raise ApprovalError("this policy decision does not call for an approval")
        lifetime = self._default_ttl if ttl is None else ttl
        if lifetime <= timedelta(0):
            raise ValueError("ttl must be positive")

        now = self._clock()
        record = ApprovalRecord(
            approval_id=str(uuid4()),
            run_id=run_id,
            step_id=decision.step_id,
            action_hash=decision.action_hash,
            approver_role=decision.approver_role,
            requested_by=requested_by,
            requested_at=now,
            expires_at=now + lifetime,
            preparation=deepcopy(dict(preparation or {})),
            resolved_args=deepcopy(dict(resolved_args or {})),
        )
        self._store.add(record)
        self._audit.record(
            run_id,
            "approval.requested",
            requested_by,
            {
                "approval_id": record.approval_id,
                "step_id": record.step_id,
                "action_hash": record.action_hash,
                "approver_role": record.approver_role,
                # Always UTC, so the trace's re-derivation matches whatever timezone a store
                # returns the instant in; for GAWE's UTC clock this is the string it always was.
                "expires_at": record.expires_at.astimezone(UTC).isoformat(),
            },
        )
        return record

    def decide(
        self,
        approval_id: str,
        *,
        decider: Principal,
        decision: Decision,
        action_hash: str,
        comment: str | None = None,
    ) -> ApprovalRecord:
        record = self._store.get(approval_id)
        now = self._clock()

        refusal: ApprovalError | None = None
        reason = ""
        if not _same(action_hash, record.action_hash):
            reason, refusal = (
                "action_hash_mismatch",
                ActionHashMismatchError(
                    "the approver was shown a different action than the one awaiting approval"
                ),
            )
        elif not record.is_open:
            reason, refusal = (
                "already_decided",
                ApprovalAlreadyDecidedError(f"approval {approval_id} was already decided"),
            )
        elif now >= record.expires_at:
            reason, refusal = "expired", ApprovalExpiredError(f"approval {approval_id} has expired")
        elif decider.user_id == record.requested_by:
            reason, refusal = (
                "self_approval",
                SeparationOfDutiesError("the requester cannot decide their own approval"),
            )
        elif self._subjects and decider.user_id == self.subject_of(record):
            reason, refusal = (
                "self_approval",
                SeparationOfDutiesError("nobody decides a change to their own access"),
            )
        elif record.approver_role not in decider.roles:
            reason, refusal = (
                "missing_role",
                ApproverNotAuthorizedError(
                    f"approving this action requires the {record.approver_role} role"
                ),
            )

        if refusal is not None:
            self._audit.record(
                record.run_id,
                "approval.refused",
                decider.user_id,
                {"approval_id": approval_id, "step_id": record.step_id, "reason": reason},
            )
            raise refusal

        try:
            with self._gate.shared(record.run_id):
                decided = self._store.record_decision(
                    approval_id,
                    decided_by=decider.user_id,
                    decision=decision,
                    comment=comment,
                    decided_at=now,
                )
        except RunFinishedError:
            self._audit.record(
                record.run_id,
                "approval.refused",
                decider.user_id,
                {"approval_id": approval_id, "step_id": record.step_id, "reason": "run_finished"},
            )
            raise
        self._audit.record(
            record.run_id,
            "approval.decided",
            decider.user_id,
            {
                "approval_id": approval_id,
                "step_id": record.step_id,
                "action_hash": record.action_hash,
                "decision": decision,
                # The comment may be sensitive; the log keeps only its hash.
                "comment_sha256": None if comment is None else sha256_hex(canonical_json(comment)),
            },
        )
        return decided

    def require_approved(
        self, *, run_id: str, step_id: str, action_hash: str, enforce_expiry: bool = True
    ) -> ApprovalRecord:
        """Return the approval authorizing exactly this action, or raise ApprovalNotGrantedError.

        `enforce_expiry=False` is for resuming an execution that already started under a valid
        approval; it must not be used to begin a new one.

        Only the latest request for the action counts (M39 D3), as in `state_for`: an older
        approval never authorizes once a newer request exists, whatever that request's state,
        and a voided approval never authorizes again.
        """
        latest = latest_request(self._store.for_step(run_id, step_id), action_hash)
        if latest is None:
            raise ApprovalNotGrantedError("no approval exists for this exact action")
        if latest.voided_at is not None:
            raise ApprovalNotGrantedError("the approval for this action was voided")
        if latest.decision != "approved":
            state = "rejected" if latest.decision == "rejected" else "pending"
            raise ApprovalNotGrantedError(f"the approval for this action is {state}")
        if enforce_expiry and self._clock() >= latest.expires_at:
            raise ApprovalNotGrantedError("the approval for this action has expired")
        return latest

    def state_for(self, *, run_id: str, step_id: str, action_hash: str) -> ApprovalStatus:
        """Where the approval for exactly this action stands (latest request for that hash)."""
        now = self._clock()
        latest = latest_request(self._store.for_step(run_id, step_id), action_hash)
        if latest is None:
            return ApprovalStatus("none")
        if latest.voided_at is not None:
            return ApprovalStatus("voided", latest)
        if latest.decision == "approved":
            return ApprovalStatus("approved", latest)
        if latest.decision == "rejected":
            return ApprovalStatus("rejected", latest)
        return ApprovalStatus("expired" if now >= latest.expires_at else "pending", latest)

    def void(self, approval_id: str, *, reason: VoidReason) -> ApprovalRecord:
        """Void an approval so it never authorizes again (M39 D3), audited `approval.voided`.

        Only an approval can be voided, once. Voiding it again for the same reason (a retry after
        a crash) changes nothing and records the event at most once.
        """
        voided = self._store.void(approval_id, reason=reason, voided_at=self._clock())
        self._audit.record(
            voided.run_id,
            "approval.voided",
            SYSTEM_ACTOR,
            {"approval_id": approval_id, "step_id": voided.step_id, "reason": reason},
            once=True,
        )
        return voided

    def expired_open(self) -> list[ApprovalRecord]:
        """Open approvals past their deadline; the orchestrator fails the waiting steps."""
        now = self._clock()
        return [r for r in self._store.open_approvals() if now >= r.expires_at]

    def void_authorizing(
        self, *, run_id: str, step_id: str, action_hash: str, reason: VoidReason
    ) -> str | None:
        """Void the approval that authorized this action, if it is the latest request and was
        approved (M39 D4), and return its approver role; None if there is none. Repeating it
        after a crash returns the same role and records nothing more."""
        latest = latest_request(self._store.for_step(run_id, step_id), action_hash)
        if latest is None or latest.decision != "approved":
            return None
        if latest.voided_at is None or latest.void_reason == reason:
            # Always through `void`, even if the store already has it voided: a crash between
            # the store's write and its audit is finished here, the event recorded once.
            self.void(latest.approval_id, reason=reason)
        return latest.approver_role

    def close_stale_for_step(self, run_id: str, step_id: str, action_hash: str) -> None:
        """Close obsolete pending snapshots before opening a refreshed approval."""
        for record in self._store.for_step(run_id, step_id):
            if not record.is_open or _same(record.action_hash, action_hash):
                continue
            try:
                closed = self._store.record_system_closure(
                    record.approval_id,
                    reason="recipient_snapshot_superseded",
                    decided_at=self._clock(),
                )
            except ApprovalAlreadyDecidedError:
                continue
            self._record_closed(closed)

    def close_for_run(self, run_id: str, *, reason: str) -> int:
        """Reject every open approval of a run that has ended, so none can be approved later.

        The closure is recorded as a rejection by the system, with the reason as its comment, and
        an `approval.closed` audit event. Returns how many were closed. A concurrent human
        decision wins: an approval that was just decided is skipped, not an error.

        M39 D7, requirement 3: a crash between a closure and its event is repaired here. Every
        approval of the run the system closed gets its `approval.closed` event, keyed by the
        approval and recorded once. The payload comes from the **stored** approval (its comment
        is its closure's reason), never from this caller's `reason`, so a replay can't append a
        second event with another reason.
        """
        closed = 0
        for record in self._store.open_approvals():
            if record.run_id != run_id:
                continue
            try:
                self._store.record_system_closure(
                    record.approval_id, reason=reason, decided_at=self._clock()
                )
            except ApprovalAlreadyDecidedError:
                continue
            closed += 1
        for record in self._store.for_run(run_id):
            if record.decided_by == SYSTEM_ACTOR and record.comment is not None:
                self._record_closed(record)
        return closed

    def _record_closed(self, record: ApprovalRecord) -> None:
        assert record.comment is not None
        self._audit.record(
            record.run_id,
            "approval.closed",
            SYSTEM_ACTOR,
            {
                "approval_id": record.approval_id,
                "step_id": record.step_id,
                "reason": record.comment,
            },
            once=True,
        )
