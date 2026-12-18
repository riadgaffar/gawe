"""Postgres implementation of ApprovalStore.

The database enforces the same rules the service checks: at most one open approval per step
(a partial unique index), a decision is all-or-nothing, and the decider differs from the
requester. A decision is applied with `WHERE decision IS NULL`, so racing deciders cannot both win.
"""

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from gawe.core.approvals import (
    SYSTEM_ACTOR,
    ApprovalAlreadyDecidedError,
    ApprovalAlreadyOpenError,
    ApprovalNotFoundError,
    ApprovalNotVoidableError,
    ApprovalRecord,
    ApprovedCall,
    Decision,
    RunFinishedError,
    VoidReason,
    check_voidable,
)
from gawe.core.records import StepNotFoundError
from gawe.core.statemachine import RUN_TERMINAL
from gawe.db.bind import Bind, connection_for

_UNIQUE_VIOLATION = "23505"
_ONE_OPEN_INDEX = "approvals_one_pending_per_step"
_REQUEST_ORDER_INDEX = "approvals_request_order"
_ORDER_RETRIES = 3

_COLUMNS = (
    "CAST(a.id AS text) AS approval_id, CAST(s.run_id AS text) AS run_id, s.step_key AS step_id, "
    "a.action_hash, a.approver_role, CAST(a.requested_by AS text) AS requested_by, "
    "a.requested_at, a.expires_at, "
    # A system closure has no user (0018): it reads back as the system actor, as in memory.
    f"CASE WHEN a.closed_by_system THEN '{SYSTEM_ACTOR}' ELSE CAST(a.decided_by AS text) END "
    "AS decided_by, a.decision, "
    "a.comment, a.decided_at, a.preparation, a.resolved_args, "
    "a.request_seq, a.voided_at, a.void_reason"
)
_FROM = "FROM approvals a JOIN steps s ON s.id = a.step_id"
_CURRENT_STEP = (
    "JOIN runs r ON r.id = s.run_id "
    "JOIN plans p ON p.id = s.plan_id AND p.version = r.current_plan_version"
)

_GET = text(f"SELECT {_COLUMNS} {_FROM} WHERE a.id = CAST(:id AS uuid)")
_GET_LOCKED = text(f"SELECT {_COLUMNS} {_FROM} WHERE a.id = CAST(:id AS uuid) FOR UPDATE OF a")
_FOR_STEP = text(
    f"SELECT {_COLUMNS} {_FROM} {_CURRENT_STEP} "
    "WHERE s.run_id = CAST(:run_id AS uuid) AND s.step_key = :step_key ORDER BY a.request_seq"
)
_FOR_RUN = text(
    f"SELECT {_COLUMNS} {_FROM} {_CURRENT_STEP} "
    "WHERE s.run_id = CAST(:run_id AS uuid) ORDER BY s.step_key, a.request_seq"
)
_LATEST_APPROVED = text(
    f"SELECT {_COLUMNS}, s.tool_version {_FROM} JOIN runs r ON r.id = s.run_id "
    "WHERE r.tenant_id = CAST(:tenant_id AS uuid) AND s.tool_name = :tool "
    "AND a.decision = 'approved' AND a.voided_at IS NULL "
    "AND a.id <> CAST(:exclude_id AS uuid) "
    "AND (CAST(:before AS timestamptz) IS NULL OR a.decided_at < CAST(:before AS timestamptz)) "
    "ORDER BY a.decided_at DESC, a.id DESC LIMIT 1"
)
_OPEN = text(f"SELECT {_COLUMNS} {_FROM} WHERE a.decision IS NULL ORDER BY a.requested_at")
_STEP_ID = text(
    f"SELECT s.id FROM steps s {_CURRENT_STEP} "
    "WHERE s.run_id = CAST(:run_id AS uuid) AND s.step_key = :step_key"
)
_INSERT = text(
    "INSERT INTO approvals (id, step_id, action_hash, approver_role, requested_by, requested_at, "
    "expires_at, preparation, resolved_args) VALUES (CAST(:id AS uuid), "
    "CAST(:step_id AS uuid), :action_hash, :approver_role, "
    "CAST(:requested_by AS uuid), :requested_at, :expires_at, "
    # request_seq is left null: the 0019 trigger numbers it one more than the step's highest.
    "CAST(:preparation AS jsonb), CAST(:resolved_args AS jsonb))"
)
_VOID = text(
    "UPDATE approvals SET voided_at = :at, void_reason = :reason "
    "WHERE id = CAST(:id AS uuid) AND decision = 'approved' AND voided_at IS NULL"
)
# M39 D7: a run takes a person's decision only while it isn't terminal and has no cancel.
_TERMINAL = ", ".join(f"'{s.value}'" for s in sorted(RUN_TERMINAL))
_RUN_OPEN = (
    "EXISTS (SELECT 1 FROM steps s JOIN runs r ON r.id = s.run_id "
    "WHERE s.id = approvals.step_id AND r.cancel_requested_at IS NULL "
    f"AND r.status NOT IN ({_TERMINAL}))"
)
_DECIDE = text(
    "UPDATE approvals SET decided_by = CAST(:decided_by AS uuid), decision = :decision, "
    "comment = :comment, decided_at = :decided_at, closed_by_system = false "
    f"WHERE id = CAST(:id AS uuid) AND decision IS NULL AND {_RUN_OPEN}"
)
_IS_RUN_OPEN = text(f"SELECT {_RUN_OPEN} FROM approvals WHERE id = CAST(:id AS uuid)")
_CLOSE = text(
    "UPDATE approvals SET decided_by = NULL, decision = 'rejected', comment = :comment, "
    "decided_at = :decided_at, closed_by_system = true "
    "WHERE id = CAST(:id AS uuid) AND decision IS NULL"
)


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


def _to_record(row: Any) -> ApprovalRecord:
    return ApprovalRecord(**dict(row))


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


class PostgresApprovalStore:
    """Pass a Connection to join the caller's transaction, or an Engine to commit per call."""

    def __init__(self, bind: Bind) -> None:
        self._bind = bind

    def add(self, record: ApprovalRecord) -> None:
        if record.voided_at is not None:
            raise ValueError("an approval is voided after it is decided")
        with connection_for(self._bind) as conn:
            step_id = conn.execute(
                _STEP_ID, {"run_id": record.run_id, "step_key": record.step_id}
            ).scalar()
            if step_id is None:
                raise StepNotFoundError(f"no step {record.step_id} in run {record.run_id}")
            params = {
                "id": record.approval_id,
                "step_id": step_id,
                "action_hash": record.action_hash,
                "approver_role": record.approver_role,
                "requested_by": record.requested_by,
                "requested_at": record.requested_at,
                "expires_at": record.expires_at,
                "preparation": json.dumps(record.preparation),
                "resolved_args": json.dumps(record.resolved_args),
            }
            for attempt in range(_ORDER_RETRIES):
                try:
                    with conn.begin_nested():
                        conn.execute(_INSERT, params)
                    return
                except DBAPIError as exc:
                    constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
                    if getattr(exc.orig, "sqlstate", None) != _UNIQUE_VIOLATION:
                        raise
                    if constraint == _ONE_OPEN_INDEX:
                        raise ApprovalAlreadyOpenError(
                            f"step {record.step_id} already has an open approval"
                        ) from exc
                    if constraint != _REQUEST_ORDER_INDEX:
                        raise
                    # A concurrent request took this number: number it again.
                    if attempt == _ORDER_RETRIES - 1:
                        raise ValueError(
                            f"request order for step {record.step_id} already taken"
                        ) from exc

    def get(self, approval_id: str) -> ApprovalRecord:
        if not _is_uuid(approval_id):
            raise ApprovalNotFoundError(f"no approval {approval_id}")
        with connection_for(self._bind) as conn:
            row = conn.execute(_GET, {"id": approval_id}).mappings().first()
        if row is None:
            raise ApprovalNotFoundError(f"no approval {approval_id}")
        return _to_record(row)

    def for_step(self, run_id: str, step_id: str) -> list[ApprovalRecord]:
        with connection_for(self._bind) as conn:
            rows = conn.execute(_FOR_STEP, {"run_id": run_id, "step_key": step_id}).mappings().all()
        return [_to_record(row) for row in rows]

    def for_run(self, run_id: str) -> list[ApprovalRecord]:
        # The current plan's steps only, as `for_step`: an older plan's approvals never show.
        if not _is_uuid(run_id):
            return []
        with connection_for(self._bind) as conn:
            rows = conn.execute(_FOR_RUN, {"run_id": run_id}).mappings().all()
        return [_to_record(row) for row in rows]

    def open_approvals(self) -> list[ApprovalRecord]:
        with connection_for(self._bind) as conn:
            rows = conn.execute(_OPEN).mappings().all()
        return [_to_record(row) for row in rows]

    def latest_approved(
        self,
        *,
        tenant_id: str,
        tool: str,
        exclude_id: str,
        decided_before: datetime | None,
    ) -> ApprovedCall | None:
        if not (_is_uuid(tenant_id) and _is_uuid(exclude_id)):
            return None
        params = {
            "tenant_id": tenant_id,
            "tool": tool,
            "exclude_id": exclude_id,
            "before": decided_before,
        }
        with connection_for(self._bind) as conn:
            row = conn.execute(_LATEST_APPROVED, params).mappings().first()
        if row is None:
            return None
        fields = dict(row)
        version = fields.pop("tool_version")
        return ApprovedCall(ApprovalRecord(**fields), version)

    def void(self, approval_id: str, *, reason: VoidReason, voided_at: datetime) -> ApprovalRecord:
        if not _is_uuid(approval_id):
            raise ApprovalNotFoundError(f"no approval {approval_id}")
        with connection_for(self._bind) as conn:
            row = conn.execute(_GET_LOCKED, {"id": approval_id}).mappings().first()
            if row is None:
                raise ApprovalNotFoundError(f"no approval {approval_id}")
            current = _to_record(row)
            voided = check_voidable(current, reason)
            if voided is not None:
                return voided
            result = conn.execute(_VOID, {"id": approval_id, "at": voided_at, "reason": reason})
            if result.rowcount != 1:
                raise ApprovalNotVoidableError(f"approval {approval_id} changed while voiding")
        return current.model_copy(update={"voided_at": voided_at, "void_reason": reason})

    def record_decision(
        self,
        approval_id: str,
        *,
        decided_by: str,
        decision: Decision,
        comment: str | None,
        decided_at: datetime,
    ) -> ApprovalRecord:
        if not _is_uuid(approval_id):
            raise ApprovalNotFoundError(f"no approval {approval_id}")
        with connection_for(self._bind) as conn:
            row = conn.execute(_GET_LOCKED, {"id": approval_id}).mappings().first()
            if row is None:
                raise ApprovalNotFoundError(f"no approval {approval_id}")
            current = _to_record(row)
            if not current.is_open:
                raise ApprovalAlreadyDecidedError(f"approval {approval_id} was already decided")
            if decided_by == SYSTEM_ACTOR:
                raise ValueError("GAWE closes an approval with record_system_closure")
            # Built first: the record's own checks (no self-decision) refuse before any write.
            decided = _decided(current, decided_by, decision, comment, decided_at)
            result = conn.execute(
                _DECIDE,
                {
                    "id": approval_id,
                    "decided_by": decided_by,
                    "decision": decision,
                    "comment": comment,
                    "decided_at": decided_at,
                },
            )
            if result.rowcount != 1:
                # The row is locked and undecided, so only the run's conditions refused it.
                if not conn.execute(_IS_RUN_OPEN, {"id": approval_id}).scalar():
                    raise RunFinishedError(f"the run of approval {approval_id} has finished")
                raise ApprovalAlreadyDecidedError(f"approval {approval_id} was already decided")
            return decided

    def record_system_closure(
        self, approval_id: str, *, reason: str, decided_at: datetime
    ) -> ApprovalRecord:
        if not _is_uuid(approval_id):
            raise ApprovalNotFoundError(f"no approval {approval_id}")
        with connection_for(self._bind) as conn:
            row = conn.execute(_GET_LOCKED, {"id": approval_id}).mappings().first()
            if row is None:
                raise ApprovalNotFoundError(f"no approval {approval_id}")
            current = _to_record(row)
            if not current.is_open:
                raise ApprovalAlreadyDecidedError(f"approval {approval_id} was already decided")
            result = conn.execute(
                _CLOSE, {"id": approval_id, "comment": reason, "decided_at": decided_at}
            )
            if result.rowcount != 1:
                raise ApprovalAlreadyDecidedError(f"approval {approval_id} was already decided")
            return _decided(current, SYSTEM_ACTOR, "rejected", reason, decided_at)
