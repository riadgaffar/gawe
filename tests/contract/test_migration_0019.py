"""Migration 0019 on pre-M39 data (M39 plan S1, design D3 and D7): the schema half.

Each test builds a schema at 0018, writes rows as GAWE wrote them before M39, then applies 0019
as Alembic does: the SQL script, then the `finalized_at` backfill. The half that drives
authorization and recovery after the migration needs S4's engine and runs there.
"""

import importlib.util
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.contract.conftest import MIGRATIONS, URL

ROOT = Path(__file__).parents[2]
TENANT = "00000000-0000-0000-0000-0000000019a1"
ALICE = "00000000-0000-0000-0000-0000000019b1"  # requests
BOB = "00000000-0000-0000-0000-0000000019b2"  # decides
LOW = "00000000-0000-4000-8000-000000000001"
HIGH = "ffffffff-ffff-4fff-bfff-fffffffffff1"
CURRENT = "a" * 64
OLDER = "b" * 64
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def wrapper() -> ModuleType:
    """0019's Alembic wrapper, loaded from its file (migrations/versions isn't a package)."""
    path = ROOT / "migrations/versions/0019_authority_lifetime.py"
    spec = importlib.util.spec_from_file_location("migration_0019", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def at_0018() -> Iterator[Any]:
    """A throwaway schema with migrations up to 0018 applied, dropped afterwards."""
    if not URL:
        pytest.skip("set GAWE_TEST_DATABASE_URL to run Postgres store tests")
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("psycopg")
    from sqlalchemy import text

    from gawe.db.session import make_engine
    from gawe.db.sqlscript import load_script, run_script

    schema = f"gawe_m0019_{uuid.uuid4().hex[:12]}"
    admin = make_engine(URL)
    with admin.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    engine = make_engine(URL, connect_args={"options": f"-c search_path={schema}"})
    try:
        with engine.begin() as conn:
            for path in MIGRATIONS:
                if path.name < "0019":
                    run_script(conn, load_script(path))
            conn.execute(
                text("INSERT INTO tenants (id, name) VALUES (CAST(:t AS uuid), 'm0019')"),
                {"t": TENANT},
            )
            for user, email in ((ALICE, "alice@m0019.test"), (BOB, "bob@m0019.test")):
                conn.execute(
                    text(
                        "INSERT INTO users (id, tenant_id, email) "
                        "VALUES (CAST(:u AS uuid), CAST(:t AS uuid), :e)"
                    ),
                    {"u": user, "t": TENANT, "e": email},
                )
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def upgrade(engine: Any) -> None:
    """Apply 0019 as its Alembic wrapper does, in one transaction."""
    from gawe.db.sqlscript import load_script, run_script

    with engine.begin() as conn:
        run_script(conn, load_script(ROOT / "migrations/sql/0019_authority_lifetime.sql"))
        wrapper().backfill_finalized(conn)


# --- writing pre-M39 rows -------------------------------------------------------------------


def sql(conn: Any, statement: str, **params: Any) -> Any:
    from sqlalchemy import text

    return conn.execute(text(statement), params)


def run(
    conn: Any,
    status: str = "running",
    *,
    completed_at: datetime | None = None,
    profile: str = "p",
    plan_steps: str = "[]",
) -> str:
    run_id = str(uuid.uuid4())
    sql(
        conn,
        "INSERT INTO runs (id, tenant_id, acting_user_id, objective, profile, status, "
        "completed_at, current_plan_version) VALUES (CAST(:r AS uuid), CAST(:t AS uuid), "
        "CAST(:u AS uuid), 'o', :profile, :status, :done, 1)",
        r=run_id,
        t=TENANT,
        u=ALICE,
        profile=profile,
        status=status,
        done=completed_at,
    )
    sql(
        conn,
        "INSERT INTO plans (run_id, version, steps, planner_model) "
        "VALUES (CAST(:r AS uuid), 1, CAST(:steps AS jsonb), 'server')",
        r=run_id,
        steps=plan_steps,
    )
    return run_id


def step(conn: Any, run_id: str, status: str, key: str = "s1", action: str = CURRENT) -> str:
    step_id = str(uuid.uuid4())
    sql(
        conn,
        "INSERT INTO steps (id, run_id, plan_id, step_key, tool_name, tool_version, "
        "args_template, action_hash, status) SELECT CAST(:s AS uuid), CAST(:r AS uuid), p.id, "
        ":key, 't', '1.0.0', '{}'::jsonb, :hash, :status FROM plans p "
        "WHERE p.run_id = CAST(:r AS uuid)",
        s=step_id,
        r=run_id,
        key=key,
        hash=action,
        status=status,
    )
    return step_id


def approval(
    conn: Any,
    step_id: str,
    decision: str | None,
    *,
    approval_id: str | None = None,
    at: datetime = T0,
    action: str = CURRENT,
    system: bool = False,
    comment: str | None = None,
) -> str:
    approval_id = approval_id or str(uuid.uuid4())
    sql(
        conn,
        "INSERT INTO approvals (id, step_id, action_hash, approver_role, requested_by, "
        "requested_at, expires_at) VALUES (CAST(:a AS uuid), CAST(:s AS uuid), :hash, 'r', "
        "CAST(:u AS uuid), :at, :expires)",
        a=approval_id,
        s=step_id,
        hash=action,
        u=ALICE,
        at=at,
        expires=at + timedelta(hours=1),
    )
    if decision is not None:
        sql(
            conn,
            "UPDATE approvals SET decision = :d, decided_at = :at, comment = :c, "
            "closed_by_system = :system, decided_by = CASE WHEN :system THEN NULL "
            "ELSE CAST(:u AS uuid) END WHERE id = CAST(:a AS uuid)",
            d=decision,
            at=at + timedelta(minutes=1),
            c=comment,
            system=system,
            u=BOB,
            a=approval_id,
        )
    return approval_id


def rows(engine: Any, step_id: str) -> dict[str, dict[str, Any]]:
    with engine.connect() as conn:
        found = sql(
            conn,
            "SELECT CAST(id AS text) AS id, request_seq, decision, closed_by_system, comment, "
            "voided_at, void_reason FROM approvals WHERE step_id = CAST(:s AS uuid)",
            s=step_id,
        ).mappings()
        return {row["id"]: dict(row) for row in found}


# --- D3: numbering existing requests ----------------------------------------------------------

# Each tie on a step that hasn't been sent: (first, second) decisions, and what the migration
# leaves for each as (request_seq, decision, voided, closed by the system).
TIES = {
    "approved and rejected": (
        "approved",
        "rejected",
        "approved",
        {"approved": (1, "approved", True, False), "rejected": (2, "rejected", False, False)},
    ),
    "approved and pending": (
        "approved",
        None,
        "approved",
        {"approved": (1, "approved", True, False), None: (2, None, False, False)},
    ),
    "pending and rejected": (
        None,
        "rejected",
        "awaiting_approval",
        {None: (1, "rejected", False, True), "rejected": (2, "rejected", False, False)},
    ),
}


@pytest.mark.parametrize("swap", [False, True], ids=["low id first", "high id first"])
@pytest.mark.parametrize("case", list(TIES))
def test_an_ambiguous_tie_is_ordered_by_decision_never_by_id(
    at_0018: Any, case: str, swap: bool
) -> None:
    first, second, status, expected = TIES[case]
    ids = (HIGH, LOW) if swap else (LOW, HIGH)
    with at_0018.begin() as conn:
        step_id = step(conn, run(conn), status)
        # Decided requests are written first: a step has at most one pending request.
        pairs = sorted(zip((first, second), ids, strict=True), key=lambda p: p[0] is None)
        by_decision = {d: approval(conn, step_id, d, approval_id=i) for d, i in pairs}
    upgrade(at_0018)
    found = rows(at_0018, step_id)
    for decision, (seq, after, voided, system) in expected.items():
        row = found[by_decision[decision]]
        assert (row["request_seq"], row["decision"]) == (seq, after), (case, decision)
        assert (row["void_reason"] == "ambiguous_order") is voided, (case, decision)
        assert row["closed_by_system"] is system, (case, decision)
        if system:
            assert row["comment"] == "ambiguous_order"


@pytest.mark.parametrize("swap", [False, True], ids=["low id first", "high id first"])
def test_two_tied_approvals_are_both_voided(at_0018: Any, swap: bool) -> None:
    with at_0018.begin() as conn:
        step_id = step(conn, run(conn), "approved")
        for approval_id in (HIGH, LOW) if swap else (LOW, HIGH):
            approval(conn, step_id, "approved", approval_id=approval_id)
    upgrade(at_0018)
    found = rows(at_0018, step_id)
    assert {r["request_seq"] for r in found.values()} == {1, 2}
    assert found[LOW]["request_seq"] == 1  # by id: the order among them is immaterial
    assert all(r["void_reason"] == "ambiguous_order" for r in found.values())


@pytest.mark.parametrize("swap", [False, True], ids=["low id first", "high id first"])
def test_a_tie_on_a_finished_step_is_ordered_by_id_and_left_alone(at_0018: Any, swap: bool) -> None:
    approved, rejected = (HIGH, LOW) if swap else (LOW, HIGH)
    with at_0018.begin() as conn:
        step_id = step(conn, run(conn, "completed", completed_at=T0), "succeeded")
        approval(conn, step_id, "approved", approval_id=approved)
        approval(conn, step_id, "rejected", approval_id=rejected)
    upgrade(at_0018)
    found = rows(at_0018, step_id)
    assert found[LOW]["request_seq"] == 1 and found[HIGH]["request_seq"] == 2
    assert all(r["voided_at"] is None and not r["closed_by_system"] for r in found.values())
    assert found[approved]["decision"] == "approved"


@pytest.mark.parametrize("status", ["executing", "verifying", "awaiting_readback"])
def test_a_tie_on_a_claimed_step_is_voided_too(at_0018: Any, status: str) -> None:
    """D3: a tie is ambiguous while the step isn't finished. A claimed step's intent may be
    re-admitted when it is proven never sent (D2), so its tie mustn't authorize that send."""
    with at_0018.begin() as conn:
        step_id = step(conn, run(conn), status)
        approval(conn, step_id, "approved", approval_id=LOW)
        approval(conn, step_id, "approved", approval_id=HIGH)
    upgrade(at_0018)
    found = rows(at_0018, step_id)
    assert {r["void_reason"] for r in found.values()} == {"ambiguous_order"}


def test_requests_are_numbered_by_time_and_an_older_action_is_never_ambiguous(
    at_0018: Any,
) -> None:
    with at_0018.begin() as conn:
        step_id = step(conn, run(conn), "approved")
        early = approval(conn, step_id, "rejected", at=T0 - timedelta(hours=1))
        # Tied in time with the current approval, but for an action the step no longer has.
        older = approval(conn, step_id, "approved", approval_id=HIGH, action=OLDER)
        current = approval(conn, step_id, "approved", approval_id=LOW)
    upgrade(at_0018)
    found = rows(at_0018, step_id)
    assert [found[i]["request_seq"] for i in (early, older, current)] == [1, 2, 3]
    assert all(r["voided_at"] is None for r in found.values())


def test_after_the_migration_a_new_request_is_next_and_numbers_never_change(
    at_0018: Any,
) -> None:
    from sqlalchemy.exc import DBAPIError

    with at_0018.begin() as conn:
        step_id = step(conn, run(conn), "awaiting_approval")
        first = approval(conn, step_id, "rejected")
    upgrade(at_0018)
    with at_0018.begin() as conn:
        later = approval(conn, step_id, None, at=T0 + timedelta(hours=1))
    assert rows(at_0018, step_id)[later]["request_seq"] == 2
    with pytest.raises(DBAPIError, match="keeps its request order"), at_0018.begin() as conn:
        sql(conn, "UPDATE approvals SET request_seq = 5 WHERE id = CAST(:a AS uuid)", a=first)


# --- D7: which terminal runs are finished ------------------------------------------------------


def closure_event(engine: Any, run_id: str, approval_id: str, step_key: str, reason: str) -> None:
    """The `approval.closed` event `close_for_run` records, through the real audit log."""
    from gawe.core.audit import AuditLog
    from gawe.db.audit_store import PostgresAuditStore

    payload = {"approval_id": approval_id, "step_id": step_key, "reason": reason}
    AuditLog(PostgresAuditStore(engine)).record(run_id, "approval.closed", "gawe.system", payload)


def finalized(engine: Any) -> dict[str, datetime | None]:
    with engine.connect() as conn:
        return {
            row[0]: row[1]
            for row in sql(conn, "SELECT CAST(id AS text), finalized_at FROM runs").all()
        }


def test_only_terminal_runs_with_finished_bookkeeping_are_marked_finished(at_0018: Any) -> None:
    done = T0 - timedelta(days=1)
    with at_0018.begin() as conn:
        clean = run(conn, "completed", completed_at=done)
        no_end = run(conn, "failed")
        live = run(conn, "running")
        open_approval = run(conn, "cancelled", completed_at=done)
        approval(conn, step(conn, open_approval, "awaiting_approval"), None)

        # Reproduced: approvals closed, then a crash before the completion hook.
        settings = run(conn, "cancelled", completed_at=done)
        sql(
            conn,
            "INSERT INTO tenant_settings_versions (tenant_id, app, version, state, settings, "
            "settings_sha256) VALUES (CAST(:t AS uuid), 'crm', 1, 'active', '{}', :h)",
            t=TENANT,
            h="c" * 64,
        )
        sql(
            conn,
            "INSERT INTO tenant_settings_versions (tenant_id, app, version, state, settings, "
            "settings_sha256, base_version, proposed_by, run_id) VALUES (CAST(:t AS uuid), "
            "'crm', 2, 'proposed', '{}', :h, 1, CAST(:u AS uuid), CAST(:r AS uuid))",
            t=TENANT,
            h="d" * 64,
            u=ALICE,
            r=settings,
        )

        people = run(conn, "completed", completed_at=done)
        sql(
            conn,
            "INSERT INTO people_changes (id, tenant_id, subject, kind, roles_added, "
            "base_revision, proposed_by, source, run_id) VALUES (CAST(:id AS uuid), "
            "CAST(:t AS uuid), CAST(:s AS uuid), 'roles', ARRAY['legal'], "
            "(SELECT auth_revision FROM users WHERE id = CAST(:s AS uuid)), CAST(:p AS uuid), "
            "'api', CAST(:r AS uuid))",
            id=str(uuid.uuid4()),
            t=TENANT,
            s=BOB,
            p=ALICE,
            r=people,
        )

        undo_ids = {"requested": "e" * 64, "used": "f" * 64}
        undone: dict[str, str] = {}
        original = run(conn, "completed", completed_at=done)
        for state, undo_id in undo_ids.items():
            record = (
                f'{{"undo_id": "{undo_id}", "tenant_id": "{TENANT}", "run_id": "{original}", '
                '"step_id": "s1", "action_hash": "' + CURRENT + '", "operation_key": "k", '
                f'"bound_version": "1", "state": "{state}", "revision": 1, '
                '"result_version": "2"}'
            )
            sql(
                conn,
                "INSERT INTO undo_records (undo_id, tenant_id, run_id, revision, state, record) "
                "VALUES (:u, CAST(:t AS uuid), CAST(:r AS uuid), 1, :state, "
                "CAST(:rec AS jsonb))",
                u=undo_id,
                t=TENANT,
                r=original,
                state=state,
                rec=record,
            )
            undone[state] = run(
                conn,
                "cancelled",
                completed_at=done,
                profile="undo",
                plan_steps=json.dumps(
                    [{"id": "restore", "tool": "t", "args": {"undo_id": undo_id}}]
                ),
            )

        # Reproduced: the system's rejection was saved, then a crash before its audit event.
        unaudited = run(conn, "cancelled", completed_at=done)
        approval(
            conn,
            step(conn, unaudited, "awaiting_approval"),
            "rejected",
            system=True,
            comment="run_cancelled",
        )
        # Two closures in one run, only one of them audited.
        half = run(conn, "cancelled", completed_at=done)
        half_closed = [
            approval(
                conn,
                step(conn, half, "awaiting_approval", key),
                "rejected",
                system=True,
                comment="run_cancelled",
            )
            for key in ("s1", "s2")
        ]
        audited = run(conn, "cancelled", completed_at=done)
        audited_closure = approval(
            conn,
            step(conn, audited, "awaiting_approval"),
            "rejected",
            system=True,
            comment="run_cancelled",
        )
        # A pending request tied with a rejection: 0019 closes it, with no event yet.
        tied = run(conn, "cancelled", completed_at=done)
        tied_step = step(conn, tied, "awaiting_approval")
        approval(conn, tied_step, "rejected")
        approval(conn, tied_step, None)

    closure_event(at_0018, half, half_closed[0], "s1", "run_cancelled")
    closure_event(at_0018, audited, audited_closure, "s1", "run_cancelled")
    # An event for the right approval with another reason isn't its closure's event.
    closure_event(at_0018, half, half_closed[1], "s2", "run_failed")

    upgrade(at_0018)
    marks = finalized(at_0018)
    unfinished = {run_id for run_id, at in marks.items() if at is None}
    assert unfinished == {
        live,
        open_approval,
        settings,
        people,
        undone["requested"],
        unaudited,
        half,
        tied,
    }
    assert marks[clean] == done
    assert marks[original] == done and marks[undone["used"]] == done and marks[audited] == done
    assert marks[no_end] is not None


def test_the_backfill_hashes_a_closure_as_close_for_run_records_it() -> None:
    """The backfill's payload hash and `close_for_run`'s event can't drift apart."""
    from gawe.core.approvals import ApprovalService, InMemoryApprovalStore
    from gawe.core.audit import AuditLog, InMemoryAuditStore
    from tests.helpers import DIGEST, signer

    audit_store = InMemoryAuditStore()
    service = ApprovalService(InMemoryApprovalStore(), signer(), AuditLog(audit_store))
    decision = signer().seal(
        policy_digest=DIGEST,
        step_id="mail",
        action_hash=CURRENT,
        outcome="needs_approval",
        rule_ids=["r"],
        reason="x",
        approver_role="legal",
    )
    record = service.request(run_id="run-1", decision=decision, requested_by="alice")
    assert service.close_for_run("run-1", reason="run_cancelled") == 1
    (event,) = [e for e in audit_store.events("run-1") if e.type == "approval.closed"]
    assert event.payload_hash == wrapper().closure_payload_hash(
        record.approval_id, "mail", "run_cancelled"
    )
