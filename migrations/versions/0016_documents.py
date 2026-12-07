"""Which document version a run read, and every attempt to start one from a document (M37)."""

from pathlib import Path

from alembic import op

from gawe.db.sqlscript import load_script, run_script

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_script(
        op.get_bind(),
        load_script(Path(__file__).resolve().parents[1] / "sql/0016_documents.sql"),
    )


def downgrade() -> None:
    # Drops the coverage record and the runs' document references; runs themselves stay.
    op.execute("DROP TABLE document_attempts")
    op.execute("DROP FUNCTION document_attempts_write_once()")
    op.execute("ALTER TABLE runs DROP COLUMN document_ref")
