"""Approvals GAWE closes itself: a rejection with no user as decider (fix found in M33 S3)."""

from pathlib import Path

from alembic import op
from sqlalchemy import text

from gawe.db.sqlscript import load_script, run_script

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_script(
        op.get_bind(),
        load_script(Path(__file__).resolve().parents[1] / "sql/0018_system_closures.sql"),
    )


def downgrade() -> None:
    # 0017's schema can't hold a decision without a user, and a decision is never undone, so a
    # database with system closures stays at 0018.
    closed = (
        op.get_bind()
        .execute(text("SELECT count(*) FROM approvals WHERE closed_by_system"))
        .scalar_one()
    )
    if closed:
        raise RuntimeError(
            f"{closed} approvals were closed by the system; 0017 can't record them. "
            "Downgrading would mean deleting or rewriting decisions, so it is refused."
        )
    op.execute("ALTER TABLE approvals DROP CONSTRAINT approvals_system_closes_by_rejecting")
    op.execute("ALTER TABLE approvals DROP CONSTRAINT approvals_decision_complete")
    op.execute(
        "ALTER TABLE approvals ADD CHECK ((decision IS NULL) = (decided_by IS NULL) "
        "AND (decision IS NULL) = (decided_at IS NULL))"
    )
    op.execute(
        """CREATE OR REPLACE FUNCTION approvals_decision_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.decision IS NOT NULL THEN
        IF NEW.decision IS DISTINCT FROM OLD.decision
            OR NEW.decided_by IS DISTINCT FROM OLD.decided_by
            OR NEW.decided_at IS DISTINCT FROM OLD.decided_at
            OR NEW.decider_revision IS DISTINCT FROM OLD.decider_revision THEN
            RAISE EXCEPTION 'an approval is decided once' USING ERRCODE = '42501';
        END IF;
    ELSIF NEW.decision IS NOT NULL THEN
        NEW.decider_revision := (SELECT auth_revision FROM users WHERE id = NEW.decided_by);
    ELSIF NEW.decider_revision IS NOT NULL THEN
        RAISE EXCEPTION 'decider_revision is set by deciding' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$"""
    )
    op.execute("ALTER TABLE approvals DROP COLUMN closed_by_system")
