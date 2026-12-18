# ruff: noqa: F811  (the harness fixtures are imported by name)
"""M39 S4 in the temporal harness: TA-V1, TA-V7's rules half, and recovery after migration
0019 over approvals the engine wrote before it (design D3, D4, D9; plan S4).

The harness, people and barriers are M38's (`tests/fixtures/temporal`): OIDC mode on Postgres,
so the authority check reads `users` and `user_roles`. M38's own rows, which S4 moved to the
decided behaviour, stay in `test_temporal_authority.py`.

Skipped unless GAWE_TEST_DATABASE_URL is set (`make test-integration`).
"""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("jwt")

from sqlalchemy import text  # noqa: E402

from tests.contract.test_temporal_authority import (  # noqa: E402, F401
    EXTERNAL_RULE,
    RULES,
    app,
    asked_again,
    awaiting_legal,
    change,
    held_after_approval,
    mail,
    offered,
    points,
    run_status,
    scenario,
)
from tests.fixtures.temporal.barriers import release_held  # noqa: E402
from tests.fixtures.temporal.db import scenario_db  # noqa: E402, F401
from tests.fixtures.temporal.mail import Mail  # noqa: E402
from tests.fixtures.temporal.people import Authority  # noqa: E402

ROOT = Path(__file__).parents[2]


def _migration() -> ModuleType:
    path = ROOT / "migrations/versions/0019_authority_lifetime.py"
    spec = importlib.util.spec_from_file_location("migration_0019", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def history(app: Any, run_id: str, step: str) -> list[tuple[int, str | None, str | None]]:
    return [
        (a.request_seq, a.decision, a.void_reason)
        for a in app.stores.approvals.for_step(run_id, step)
    ]


# -- TA-V1: a voided approval never authorizes again -----------------------------------------


def test_v1_a_restored_role_a_retry_and_a_restart_never_revive_a_voided_approval(
    app: Any, change: Authority, mail: Mail
) -> None:
    run_id = held_after_approval(app)
    change.remove_role("lee", "legal_reviewer")
    assert release_held(app) == 1
    app.settle()
    asked_again(app, run_id, "mail", "lou")

    change.add_role("lee", "legal_reviewer")  # restored: the voided approval stays void
    app.service._orch.advance(run_id)  # a retry
    app.settle()
    assert mail.accepted() == [] and run_status(app, run_id) == "paused_for_approval"
    after = app.restart()
    try:
        after.settle()
        assert mail.accepted() == [] and run_status(after, run_id) == "paused_for_approval"
        assert history(after, run_id, "mail") == [
            (1, "approved", "approver_lost"),
            (2, None, None),
        ]
        (item,) = offered(after, "lee", run_id)  # only the fresh request
        assert after.decide("lee", item).status_code == 200
        after.settle()
        assert len(mail.accepted()) == 1
        assert run_status(after, run_id) == "completed"
    finally:
        after.close()


# -- TA-V7's rules half ----------------------------------------------------------------------


def test_v7_finance_rules_then_the_approver_lost_asks_finance_without_conflict(
    app: Any, change: Authority, mail: Mail, tmp_path: Path
) -> None:
    """TA-S2's rules change, then the approver is lost: decided again without the recipient
    flag, so `changed-recipients-need-legal` doesn't match and finance is asked, no conflict."""
    run_id = held_after_approval(app)
    mail.rules = change.change_rules(
        RULES, tmp_path / "rules.yaml", EXTERNAL_RULE, "legal_reviewer", "finance_approver"
    )
    change.disable("lee")
    after = app.restart()
    try:
        after.settle()
        assert mail.accepted() == []
        decision = after.stores.steps.get(run_id, "mail").policy_decision
        assert decision is not None and decision.outcome == "needs_approval"
        assert decision.approver_role == "finance_approver"
        assert "changed-recipients-need-legal" not in decision.rule_ids
        assert not any(r.startswith("engine.") for r in decision.rule_ids)
        assert offered(after, "fin", run_id) and not offered(after, "lou", run_id)
        (item,) = offered(after, "fin", run_id)
        assert after.decide("fin", item).status_code == 200
        after.settle()
        assert len(mail.accepted()) == 1
    finally:
        after.close()


# -- recovery after migration 0019 over requests the engine wrote before it ------------------


def downgrade_then_tie(engine: Any, run_id: str, step: str, *, decided: bool) -> None:
    """Take the schema back to 0018 with 0019's own downgrade, then add a request tied in
    time with the step's existing one, as a pre-M39 duplicate would have been stored: inserted
    undecided (the store's guard), then, if `decided`, decided as the existing one was."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            _migration().downgrade()
        columns = [
            row[0]
            for row in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'approvals' AND table_schema = current_schema() "
                    "AND column_name <> 'id' ORDER BY ordinal_position"
                )
            )
        ]
        undecided = {"decided_by", "decision", "comment", "decided_at", "decider_revision"}
        copied = [c for c in columns if c not in undecided]
        listed = ", ".join(copied)
        existing = (
            "(SELECT a.id FROM approvals a JOIN steps s ON s.id = a.step_id "
            "WHERE s.run_id = CAST(:run AS uuid) AND s.step_key = :step)"
        )
        duplicate = conn.execute(
            text(
                f"INSERT INTO approvals (id, {listed}) SELECT gen_random_uuid(), {listed} "
                f"FROM approvals WHERE id = {existing} RETURNING id"
            ),
            {"run": run_id, "step": step},
        ).scalar_one()
        if decided:
            conn.execute(
                text(
                    "UPDATE approvals d SET decided_by = e.decided_by, decision = e.decision, "
                    "comment = e.comment, decided_at = e.decided_at, "
                    "decider_revision = e.decider_revision FROM approvals e "
                    "WHERE d.id = :dup AND e.step_id = d.step_id AND e.id <> d.id"
                ),
                {"dup": duplicate},
            )


def upgrade(engine: Any) -> None:
    from gawe.db.sqlscript import load_script, run_script

    with engine.begin() as conn:
        run_script(conn, load_script(ROOT / "migrations/sql/0019_authority_lifetime.sql"))
        _migration().backfill_finalized(conn)


def test_a_waiting_steps_tied_approvals_never_send_and_the_step_asks_again(
    app: Any, mail: Mail
) -> None:
    """Approved and approved, tied (D3's table): both are voided, recovery sends nothing under
    either, and the step asks again; its history shows the order."""
    run_id = held_after_approval(app)
    engine = app.scenario.engine
    downgrade_then_tie(engine, run_id, "mail", decided=True)
    upgrade(engine)
    after = app.restart()
    try:
        after.settle()
        assert mail.accepted() == []
        assert run_status(after, run_id) == "paused_for_approval"
        assert history(after, run_id, "mail") == [
            (1, "approved", "ambiguous_order"),
            (2, "approved", "ambiguous_order"),
            (3, None, None),
        ]
        (item,) = offered(after, "lee", run_id)
        assert after.decide("lee", item).status_code == 200
        after.settle()
        assert len(mail.accepted()) == 1
    finally:
        after.close()


def test_a_waiting_steps_approved_and_pending_tie_waits_for_the_pending_one(
    app: Any, mail: Mail
) -> None:
    run_id, _ = awaiting_legal(app)
    engine = app.scenario.engine
    with engine.begin() as conn:  # the existing request decided, as before the duplicate
        conn.execute(
            text(
                "UPDATE approvals SET decision = 'approved', decided_at = requested_at, "
                "decided_by = (SELECT id FROM users WHERE email LIKE 'lee@%') "
                "WHERE step_id = (SELECT id FROM steps WHERE run_id = CAST(:run AS uuid))"
            ),
            {"run": run_id},
        )
    downgrade_then_tie(engine, run_id, "mail", decided=False)  # the duplicate is pending
    upgrade(engine)
    after = app.restart()
    try:
        after.settle()
        assert mail.accepted() == []
        assert history(after, run_id, "mail") == [
            (1, "approved", "ambiguous_order"),
            (2, None, None),
        ]
        (item,) = offered(after, "lee", run_id)
        assert after.decide("lee", item).status_code == 200
        after.settle()
        assert len(mail.accepted()) == 1
    finally:
        after.close()
