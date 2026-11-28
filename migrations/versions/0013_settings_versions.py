"""Versions of each tenant's app settings, and the version each run reads (M30)."""

from pathlib import Path

from alembic import op

from gawe.db.sqlscript import load_script, run_script

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_script(
        op.get_bind(),
        load_script(Path(__file__).resolve().parents[1] / "sql/0013_settings_versions.sql"),
    )


def downgrade() -> None:
    # Drops every stored settings version: tenants go back to the file's values or the defaults.
    op.execute("ALTER TABLE runs DROP COLUMN settings_version")
    op.execute("DROP TABLE tenant_settings_versions")
    op.execute("DROP FUNCTION tenant_settings_versions_guard()")
