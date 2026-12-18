"""Governed people changes are checked when applied, fenced against stale workers (M39 D6)."""

from pathlib import Path

from alembic import op

from gawe.db.sqlscript import load_script, run_script

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

_SQL = Path(__file__).resolve().parents[1] / "sql"


def upgrade() -> None:
    run_script(op.get_bind(), load_script(_SQL / "0020_governed_fence.sql"))


def downgrade() -> None:
    # Back to 0017's one-argument function: an older engine applies run-backed changes without
    # a fence, as it did before M39. Its body is read from 0017's own script, unchanged.
    script = (_SQL / "0017_people_changes.sql").read_text()
    start = script.index("CREATE FUNCTION apply_people_change(change_id uuid)")
    end = script.index("END $$;", start) + len("END $$;")
    op.execute("DROP FUNCTION apply_people_change(uuid, text, text, integer, timestamptz)")
    run_script(op.get_bind(), script[start:end])  # raw: the body's `::` casts stay as they are
    op.execute(
        "DO $$ BEGIN EXECUTE format('ALTER FUNCTION apply_people_change(uuid) "
        "SET search_path = pg_catalog, %I, pg_temp', current_schema()); END $$"
    )
    op.execute("REVOKE ALL ON FUNCTION apply_people_change(uuid) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION apply_people_change(uuid) TO gawe_app")
