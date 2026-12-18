"""How long authority lasts in a run (M39): approval order and voiding, proof of non-dispatch,
the authorization generation, a registered cancel and a finished mark."""

from pathlib import Path
from typing import Any

from alembic import op
from sqlalchemy import text

from gawe.core.canonical import canonical_json, sha256_hex
from gawe.db.sqlscript import load_script, run_script

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

# Kept here, not imported from the engine: what a migration wrote mustn't move with later code.
_SYSTEM_ACTOR = "gawe.system"
_CLOSED = "approval.closed"
_TERMINAL = ("completed", "failed", "cancelled", "denied", "unknown")

# Terminal runs whose bookkeeping may be unfinished (M39 plan S1). They stay unfinalized, so
# the run_finish sweep finishes them; every other terminal run is finished as of its end.
_UNFINISHED_SQL = """
SELECT r.id::text FROM runs r
 WHERE r.status = ANY(:terminal) AND r.finalized_at IS NULL AND (
    EXISTS (SELECT 1 FROM approvals a JOIN steps s ON s.id = a.step_id
             WHERE s.run_id = r.id AND a.decision IS NULL)
    OR EXISTS (SELECT 1 FROM tenant_settings_versions v
                WHERE v.run_id = r.id AND v.state = 'proposed')
    OR EXISTS (SELECT 1 FROM people_changes c
                WHERE c.run_id = r.id AND c.state = 'proposed')
    OR (r.profile = 'undo' AND EXISTS (
            SELECT 1 FROM plans p
              CROSS JOIN LATERAL jsonb_array_elements(p.steps) e
              JOIN undo_records u ON u.undo_id = e->'args'->>'undo_id'
             WHERE p.run_id = r.id AND u.state = 'requested'))
 )
"""

_SYSTEM_CLOSURES_SQL = """
SELECT s.run_id::text AS run_id, a.id::text AS approval_id, s.step_key, a.comment
  FROM approvals a JOIN steps s ON s.id = a.step_id JOIN runs r ON r.id = s.run_id
 WHERE a.closed_by_system AND r.status = ANY(:terminal) AND r.finalized_at IS NULL
"""

_EVENT_HASHES_SQL = """
SELECT payload_hash FROM audit_events
 WHERE run_id = CAST(:run_id AS uuid) AND type = :type AND actor = :actor
"""


def closure_payload_hash(approval_id: str, step_key: str, reason: str | None) -> str:
    """The payload hash `close_for_run` gives an `approval.closed` event for this approval."""
    payload: dict[str, Any] = {"approval_id": approval_id, "step_id": step_key, "reason": reason}
    return sha256_hex(canonical_json(payload))


def unfinished_runs(bind: Any) -> set[str]:
    """Terminal runs that must stay unfinalized: S1's four cases, the closure one per approval."""
    terminal = list(_TERMINAL)
    runs = {row[0] for row in bind.execute(text(_UNFINISHED_SQL), {"terminal": terminal})}
    recorded: dict[str, set[str]] = {}
    for closure in bind.execute(text(_SYSTEM_CLOSURES_SQL), {"terminal": terminal}).mappings():
        run_id = closure["run_id"]
        if run_id not in recorded:
            recorded[run_id] = {
                row[0]
                for row in bind.execute(
                    text(_EVENT_HASHES_SQL),
                    {"run_id": run_id, "type": _CLOSED, "actor": _SYSTEM_ACTOR},
                )
            }
        expected = closure_payload_hash(
            closure["approval_id"], closure["step_key"], closure["comment"]
        )
        if expected not in recorded[run_id]:
            runs.add(run_id)
    return runs


def backfill_finalized(bind: Any) -> None:
    """Mark every terminal run finished as of its end, except those `unfinished_runs` names.
    The migration test calls this after applying the SQL script, as `upgrade` does."""
    unfinished = sorted(unfinished_runs(bind))
    bind.execute(
        text(
            "UPDATE runs SET finalized_at = COALESCE(completed_at, now()) "
            "WHERE status = ANY(:terminal) AND finalized_at IS NULL "
            "AND NOT (CAST(id AS text) = ANY(:unfinished))"
        ),
        {"terminal": list(_TERMINAL), "unfinished": unfinished},
    )


def upgrade() -> None:
    bind = op.get_bind()
    run_script(
        bind, load_script(Path(__file__).resolve().parents[1] / "sql/0019_authority_lifetime.sql")
    )
    backfill_finalized(bind)


def downgrade() -> None:
    # 0018 can't hold what would be lost here, and losing it would weaken a decision: a voided
    # approval would read as approved again, a later generation's writes would lose their key,
    # and a registered cancel on a live run would be forgotten. Those databases stay at 0019.
    bind = op.get_bind()
    blockers = {
        "approvals were voided": "SELECT count(*) FROM approvals WHERE voided_at IS NOT NULL",
        "steps were authorized again": (
            "SELECT count(*) FROM steps WHERE authorization_generation > 0"
        ),
        "live runs have a registered cancel": (
            "SELECT count(*) FROM runs WHERE cancel_requested_at IS NOT NULL "
            "AND status NOT IN ('completed', 'failed', 'cancelled', 'denied', 'unknown')"
        ),
    }
    for what, sql in blockers.items():
        count = bind.execute(text(sql)).scalar_one()
        if count:
            raise RuntimeError(f"{count} {what}; 0018 can't record that: downgrade refused.")
    for statement in (
        "DROP TRIGGER runs_cancel_and_finish_once ON runs",
        "DROP FUNCTION runs_cancel_and_finish_once()",
        "ALTER TABLE runs DROP CONSTRAINT runs_finalized_when_terminal",
        "ALTER TABLE runs DROP CONSTRAINT runs_cancel_complete",
        "ALTER TABLE runs DROP COLUMN finalized_at",
        "ALTER TABLE runs DROP COLUMN cancel_requested_by",
        "ALTER TABLE runs DROP COLUMN cancel_requested_at",
        "DROP TRIGGER steps_generation_forward ON steps",
        "DROP FUNCTION steps_generation_forward()",
        "ALTER TABLE steps DROP COLUMN authorization_generation",
        "DROP TRIGGER executions_outcome_once ON executions",
        "DROP FUNCTION executions_outcome_once()",
        "ALTER TABLE executions DROP COLUMN retryable",
        "ALTER TABLE executions DROP COLUMN reached_target",
        "DROP TRIGGER approvals_request_seq ON approvals",
        "DROP FUNCTION approvals_request_seq()",
        "DROP INDEX approvals_request_order",
        "ALTER TABLE approvals DROP COLUMN void_reason",
        "ALTER TABLE approvals DROP COLUMN voided_at",
        "ALTER TABLE approvals DROP COLUMN request_seq",
    ):
        op.execute(statement)
