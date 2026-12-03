"""People and services, provider sign-ins, sign-in requests and sessions (M32)."""

from pathlib import Path

from alembic import op
from sqlalchemy import text

from gawe.db.sqlscript import load_script, run_script

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_script(
        op.get_bind(),
        load_script(Path(__file__).resolve().parents[1] / "sql/0014_identity.sql"),
    )


def downgrade() -> None:
    # Drops every provider link, sign-in and session, and every user's kind and status. A service
    # has no email, which the old schema can't hold, so services must be removed first.
    services = op.get_bind().execute(text("SELECT count(*) FROM users WHERE kind = 'service'"))
    if services.scalar_one():
        raise RuntimeError(
            "downgrade of 0014 refused: service users have no email; remove them first"
        )
    op.execute("DROP TABLE sessions")
    op.execute("DROP TABLE oidc_sign_ins")
    op.execute("DROP TABLE user_identities")
    op.execute("DROP FUNCTION identity_marks_guard()")

    op.execute(
        """
        ALTER TABLE user_roles
            DROP CONSTRAINT user_roles_user_fkey,
            DROP CONSTRAINT user_roles_role_fkey,
            ADD CONSTRAINT user_roles_user_id_fkey FOREIGN KEY (user_id)
                REFERENCES users (id) ON DELETE CASCADE,
            ADD CONSTRAINT user_roles_role_id_fkey FOREIGN KEY (role_id)
                REFERENCES roles (id) ON DELETE CASCADE,
            DROP COLUMN tenant_id
        """
    )
    op.execute("ALTER TABLE roles DROP CONSTRAINT roles_tenant_id_id_key")

    op.execute("DROP TRIGGER users_status_guard ON users")
    op.execute("DROP FUNCTION users_status_guard()")
    op.execute("DROP INDEX users_tenant_email_ci")
    op.execute(
        """
        ALTER TABLE users
            ADD CONSTRAINT users_tenant_id_email_key UNIQUE (tenant_id, email),
            DROP CONSTRAINT users_email_by_kind,
            DROP CONSTRAINT users_email_not_blank,
            DROP CONSTRAINT users_invited_is_person,
            DROP CONSTRAINT users_tenant_id_id_kind_key,
            ALTER COLUMN email SET NOT NULL,
            DROP COLUMN kind,
            DROP COLUMN status
        """
    )
    op.execute("DROP FUNCTION identity_integrity_problems()")
