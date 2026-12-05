"""People shown by name: the application may write display names, within a check (M36)."""

from pathlib import Path

from alembic import op

from gawe.db.sqlscript import load_script, run_script

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_script(
        op.get_bind(),
        load_script(Path(__file__).resolve().parents[1] / "sql/0015_display_names.sql"),
    )


def downgrade() -> None:
    # Keeps every stored name; only the application's right to change them and the check go.
    op.execute("REVOKE UPDATE (display_name) ON users FROM gawe_app")
    op.execute("ALTER TABLE users DROP CONSTRAINT users_display_name_shape")
    op.execute("DROP FUNCTION display_name_problems()")
