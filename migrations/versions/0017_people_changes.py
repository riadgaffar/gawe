"""Governed changes to people and roles: revisions, the change record, the apply function (M33)."""

from pathlib import Path

from alembic import op

from gawe.db.sqlscript import load_script, run_script

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_script(
        op.get_bind(),
        load_script(Path(__file__).resolve().parents[1] / "sql/0017_people_changes.sql"),
    )


def downgrade() -> None:
    # Drops the change record, the functions and both revisions. Roles and statuses that changes
    # applied stay as they are.
    op.execute("REVOKE ALL ON FUNCTION apply_people_change(uuid) FROM gawe_app")
    op.execute("REVOKE ALL ON FUNCTION people_lock_tenant(uuid) FROM gawe_app")
    op.execute("REVOKE ALL ON FUNCTION people_governing_pair(uuid) FROM gawe_app")
    op.execute("REVOKE ALL ON FUNCTION people_set_grantable_roles(uuid, text[]) FROM gawe_app")
    op.execute("REVOKE ALL ON people_changes FROM gawe_app")
    op.execute("REVOKE ALL ON grantable_roles FROM gawe_app")
    op.execute("DROP FUNCTION apply_people_change(uuid)")
    op.execute("DROP FUNCTION people_refuse(text)")
    op.execute("DROP FUNCTION people_governing_pair(uuid)")
    op.execute("DROP FUNCTION people_lock_tenant(uuid)")
    op.execute("DROP TABLE people_changes")
    op.execute("DELETE FROM maintenance_jobs WHERE record->>'kind' = 'people_changes'")
    op.execute("ALTER TABLE maintenance_jobs DROP CONSTRAINT maintenance_jobs_tenant_scope")
    op.execute(
        "ALTER TABLE maintenance_jobs ADD CONSTRAINT maintenance_jobs_tenant_scope CHECK ("
        "(run_id IS NULL) = (record->>'kind' IS NOT DISTINCT FROM 'daily_review'))"
    )
    op.execute("DROP FUNCTION people_changes_state_guard()")
    op.execute("DROP FUNCTION people_changes_insert_guard()")
    op.execute("DROP FUNCTION people_set_grantable_roles(uuid, text[])")
    op.execute("DROP TABLE grantable_roles")
    op.execute("DROP TRIGGER approvals_decision_guard ON approvals")
    op.execute("DROP TRIGGER approvals_insert_guard ON approvals")
    op.execute("DROP FUNCTION approvals_decision_guard()")
    op.execute("DROP FUNCTION approvals_insert_guard()")
    op.execute("ALTER TABLE approvals DROP COLUMN decider_revision")
    op.execute("DROP TRIGGER user_roles_auth_revision ON user_roles")
    op.execute("DROP FUNCTION user_roles_auth_revision()")
    op.execute("DROP TRIGGER users_auth_revision ON users")
    op.execute("DROP FUNCTION users_auth_revision()")
    op.execute("ALTER TABLE users DROP COLUMN auth_revision")
