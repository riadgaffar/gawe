"""What the operator commands do, separate from argument parsing so tests can call them.

Each runs in one transaction with the owner's database login. Since M33, the commands that
change a person (invite, roles, disable, enable) take the tenant lock first, as the API does,
record what they changed in `people_changes` as applied by the operator, and refuse to leave the
tenant without a governing pair (an active admin and a different active security_admin) unless
told to: `allow_no_governing_pair`, for a tenant's first setup and for recovery. They stay
ungoverned otherwise: they are the way out when the API can't be used.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Connection, Engine, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.types import Text

from gawe.auth.names import check_name
from gawe.auth.sessions import revoke_user_sessions, utc_now
from gawe.db.people_changes_store import governing_pair, lock_tenant


class AdminError(Exception):
    """The command can't be done as asked; nothing was changed."""


def _checked_name(raw: str) -> str:
    """The name as stored and shown (M36 D2), or an error naming the rule it broke."""
    checked = check_name(raw)
    if checked.name is None:
        raise AdminError(f"that name can't be used ({checked.problem})")
    return checked.name


@dataclass(frozen=True)
class Person:
    user_id: str
    email: str
    status: str
    revision: int = 0


NO_PAIR = (
    "this would leave the tenant without a governing pair (an active admin and a different "
    "active security_admin), so nobody could approve people changes through the API; for a "
    "tenant's first setup or for recovery, run it again with --allow-no-governing-pair"
)

_RECORD = text(
    "INSERT INTO people_changes (id, tenant_id, subject, email, kind, display_name, roles_added, "
    "roles_removed, base_revision, source, state, settled_at) VALUES (gen_random_uuid(), "
    "CAST(:t AS uuid), CAST(:u AS uuid), :email, :kind, :name, :added, :removed, "
    "CAST(:base AS bigint), 'operator', 'applied', now())"
).bindparams(bindparam("added", type_=ARRAY(Text)), bindparam("removed", type_=ARRAY(Text)))


def _record(
    conn: Connection,
    tenant_id: str,
    kind: str,
    user_id: str,
    *,
    base: int | None,
    email: str | None = None,
    name: str | None = None,
    added: Sequence[str] = (),
    removed: Sequence[str] = (),
) -> None:
    """Records an operator's change as applied, with no run (M33 D7)."""
    conn.execute(
        _RECORD,
        {
            "t": tenant_id,
            "u": user_id,
            "email": email,
            "kind": kind,
            "name": name,
            "added": sorted(set(added)),
            "removed": sorted(set(removed)),
            "base": base,
        },
    )


def _keep_pair(conn: Connection, tenant_id: str, allow: bool) -> None:
    if not allow and not governing_pair(conn, tenant_id):
        raise AdminError(NO_PAIR)


def _lock(conn: Connection, tenant: str) -> str:
    tenant_id = resolve_tenant(conn, tenant)
    lock_tenant(conn, tenant_id)
    return tenant_id


def resolve_tenant(conn: Connection, tenant: str) -> str:
    row = conn.execute(
        text("SELECT CAST(id AS text) FROM tenants WHERE CAST(id AS text) = :t OR name = :t"),
        {"t": tenant},
    ).all()
    if len(row) != 1:
        raise AdminError(f"no single tenant named {tenant!r}")
    return str(row[0][0])


def _person(conn: Connection, tenant_id: str, email: str, *, lock: bool = False) -> Person | None:
    row = (
        conn.execute(
            text(
                "SELECT CAST(id AS text) AS user_id, email, status, auth_revision AS revision "
                "FROM users "
                "WHERE tenant_id = CAST(:t AS uuid) AND lower(email) = lower(:e) "
                f"AND kind = 'person'{' FOR UPDATE' if lock else ''}"
            ),
            {"t": tenant_id, "e": email},
        )
        .mappings()
        .first()
    )
    return None if row is None else Person(**row)


def _require_person(conn: Connection, tenant_id: str, email: str) -> Person:
    person = _person(conn, tenant_id, email, lock=True)
    if person is None:
        raise AdminError(f"no person with the email {email!r} in this tenant")
    return person


def _has_link(conn: Connection, user_id: str) -> bool:
    return (
        conn.execute(
            text("SELECT 1 FROM user_identities WHERE user_id = CAST(:u AS uuid)"), {"u": user_id}
        ).first()
        is not None
    )


def _role_id(conn: Connection, tenant_id: str, name: str) -> str:
    conn.execute(
        text(
            "INSERT INTO roles (tenant_id, name) VALUES (CAST(:t AS uuid), :n) "
            "ON CONFLICT (tenant_id, name) DO NOTHING"
        ),
        {"t": tenant_id, "n": name},
    )
    return str(
        conn.execute(
            text(
                "SELECT CAST(id AS text) FROM roles "
                "WHERE tenant_id = CAST(:t AS uuid) AND name = :n"
            ),
            {"t": tenant_id, "n": name},
        ).scalar_one()
    )


def _check_role_names(names: Iterable[str]) -> None:
    for name in names:
        if not name or len(name) > 64 or not name.replace("_", "").isalnum() or not name.islower():
            raise AdminError(f"{name!r} is not a role name (lowercase letters, digits, _)")


def set_roles(
    conn: Connection, tenant_id: str, user_id: str, add: Sequence[str], remove: Sequence[str]
) -> tuple[list[str], list[str]]:
    """Adds and removes roles; returns the ones actually added and removed."""
    _check_role_names([*add, *remove])
    added: list[str] = []
    removed: list[str] = []
    for name in dict.fromkeys(add):
        done = conn.execute(
            text(
                "INSERT INTO user_roles (tenant_id, user_id, role_id) "
                "VALUES (CAST(:t AS uuid), CAST(:u AS uuid), CAST(:r AS uuid)) "
                "ON CONFLICT DO NOTHING"
            ),
            {"t": tenant_id, "u": user_id, "r": _role_id(conn, tenant_id, name)},
        )
        if done.rowcount:
            added.append(name)
    for name in dict.fromkeys(remove):
        done = conn.execute(
            text(
                "DELETE FROM user_roles ur USING roles r "
                "WHERE ur.tenant_id = CAST(:t AS uuid) AND ur.user_id = CAST(:u AS uuid) "
                "AND r.tenant_id = ur.tenant_id AND r.id = ur.role_id AND r.name = :n"
            ),
            {"t": tenant_id, "u": user_id, "n": name},
        )
        if done.rowcount:
            removed.append(name)
    return added, removed


def roles_of(conn: Connection, tenant_id: str, user_id: str) -> list[str]:
    rows = conn.execute(
        text(
            "SELECT r.name FROM user_roles ur JOIN roles r "
            "ON r.tenant_id = ur.tenant_id AND r.id = ur.role_id "
            "WHERE ur.tenant_id = CAST(:t AS uuid) AND ur.user_id = CAST(:u AS uuid) ORDER BY 1"
        ),
        {"t": tenant_id, "u": user_id},
    ).all()
    return [r[0] for r in rows]


# -- the commands ---------------------------------------------------------------------------


def invite(
    engine: Engine,
    tenant: str,
    email: str,
    *,
    roles: Sequence[str] = (),
    display_name: str | None = None,
    allow_no_governing_pair: bool = False,
) -> str:
    """Invites a person by email, or re-invites an unlinked one. Returns their user id."""
    if "@" not in email or email != email.strip():
        raise AdminError(f"{email!r} is not an email address")
    if display_name is not None:
        display_name = _checked_name(display_name)
    with engine.begin() as conn:
        tenant_id = _lock(conn, tenant)
        person = _person(conn, tenant_id, email, lock=True)
        if person is None:
            user_id = str(
                conn.execute(
                    text(
                        "INSERT INTO users (tenant_id, email, display_name, kind, status) "
                        "VALUES (CAST(:t AS uuid), :e, :n, 'person', 'invited') "
                        "RETURNING CAST(id AS text)"
                    ),
                    {"t": tenant_id, "e": email, "n": display_name},
                ).scalar_one()
            )
        else:
            if _has_link(conn, person.user_id):
                raise AdminError("that person is already linked to a provider account")
            if person.status == "disabled":
                raise AdminError("that person is disabled; enable them instead")
            user_id = person.user_id
            conn.execute(
                text("UPDATE users SET status = 'invited' WHERE id = CAST(:u AS uuid)"),
                {"u": user_id},
            )
        added, _ = set_roles(conn, tenant_id, user_id, roles, ())
        _record(
            conn,
            tenant_id,
            "invite",
            user_id,
            base=None if person is None else person.revision,
            email=email if person is None else person.email,
            name=display_name if person is None else None,
            added=added,
        )
        _keep_pair(conn, tenant_id, allow_no_governing_pair)
    return user_id


def link(engine: Engine, tenant: str, email: str, *, issuer: str, subject: str) -> None:
    """Links a person to a provider account by its user ID, with no email check (for providers
    that don't say whether an email is verified)."""
    with engine.begin() as conn:
        tenant_id = resolve_tenant(conn, tenant)
        person = _require_person(conn, tenant_id, email)
        if person.status == "disabled":
            raise AdminError("that person is disabled; enable them first")
        if _has_link(conn, person.user_id):
            raise AdminError("that person is already linked")
        conn.execute(
            text(
                "INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind) "
                "VALUES (:i, :s, CAST(:t AS uuid), CAST(:u AS uuid), 'person')"
            ),
            {"i": issuer, "s": subject, "t": tenant_id, "u": person.user_id},
        )
        conn.execute(
            text("UPDATE users SET status = 'active' WHERE id = CAST(:u AS uuid)"),
            {"u": person.user_id},
        )


def disable(
    engine: Engine,
    tenant: str,
    email: str,
    *,
    now: datetime | None = None,
    allow_no_governing_pair: bool = False,
) -> int:
    """Disables a person and revokes their sessions in one transaction. Returns how many."""
    with engine.begin() as conn:
        tenant_id = _lock(conn, tenant)
        person = _require_person(conn, tenant_id, email)
        conn.execute(
            text("UPDATE users SET status = 'disabled' WHERE id = CAST(:u AS uuid)"),
            {"u": person.user_id},
        )
        if person.status != "disabled":
            _record(conn, tenant_id, "disable", person.user_id, base=person.revision)
        _keep_pair(conn, tenant_id, allow_no_governing_pair)
        return revoke_user_sessions(conn, person.user_id, now or utc_now())


def disable_user(
    engine: Engine,
    tenant_id: str,
    user_id: str,
    *,
    now: datetime | None = None,
    allow_no_governing_pair: bool = False,
) -> int:
    """The same as `disable`, by user id (services, and tests). A service isn't recorded as a
    people change: people changes are about people."""
    with engine.begin() as conn:
        lock_tenant(conn, tenant_id)
        before = (
            conn.execute(
                text(
                    "SELECT kind, status, auth_revision FROM users "
                    "WHERE tenant_id = CAST(:t AS uuid) AND id = CAST(:u AS uuid) FOR UPDATE"
                ),
                {"t": tenant_id, "u": user_id},
            )
            .mappings()
            .first()
        )
        if before is None:
            raise AdminError("no such user in this tenant")
        conn.execute(
            text("UPDATE users SET status = 'disabled' WHERE id = CAST(:u AS uuid)"),
            {"u": user_id},
        )
        if before["kind"] == "person" and before["status"] != "disabled":
            _record(conn, tenant_id, "disable", user_id, base=int(before["auth_revision"]))
        _keep_pair(conn, tenant_id, allow_no_governing_pair)
        return revoke_user_sessions(conn, user_id, now or utc_now())


def enable(
    engine: Engine, tenant: str, email: str, *, allow_no_governing_pair: bool = False
) -> str:
    """Re-enables a person: active if linked, else invited again. Returns the new status."""
    with engine.begin() as conn:
        tenant_id = _lock(conn, tenant)
        person = _require_person(conn, tenant_id, email)
        status = "active" if _has_link(conn, person.user_id) else "invited"
        conn.execute(
            text("UPDATE users SET status = :s WHERE id = CAST(:u AS uuid)"),
            {"s": status, "u": person.user_id},
        )
        if person.status == "disabled":
            _record(conn, tenant_id, "enable", person.user_id, base=person.revision)
        _keep_pair(conn, tenant_id, allow_no_governing_pair)
        return status


def change_roles(
    engine: Engine,
    tenant: str,
    email: str,
    *,
    add: Sequence[str],
    remove: Sequence[str],
    allow_no_governing_pair: bool = False,
) -> list[str]:
    with engine.begin() as conn:
        tenant_id = _lock(conn, tenant)
        person = _require_person(conn, tenant_id, email)
        added, removed = set_roles(conn, tenant_id, person.user_id, add, remove)
        both = set(added) & set(removed)  # added and then removed again: no change to record
        added = [r for r in added if r not in both]
        removed = [r for r in removed if r not in both]
        if added or removed:
            _record(
                conn,
                tenant_id,
                "roles",
                person.user_id,
                base=person.revision,
                added=added,
                removed=removed,
            )
        _keep_pair(conn, tenant_id, allow_no_governing_pair)
        return roles_of(conn, tenant_id, person.user_id)


def add_service(
    engine: Engine,
    tenant: str,
    *,
    issuer: str,
    subject: str,
    client_id: str,
    display_name: str,
    roles: Sequence[str] = (),
) -> str:
    """Registers a script: a service user (no email) linked to (issuer, subject) with its client."""
    if not client_id or not subject or not issuer:
        raise AdminError("a service needs its issuer, subject and client id")
    display_name = _checked_name(display_name)
    with engine.begin() as conn:
        tenant_id = resolve_tenant(conn, tenant)
        user_id = str(
            conn.execute(
                text(
                    "INSERT INTO users (tenant_id, email, display_name, kind, status) "
                    "VALUES (CAST(:t AS uuid), NULL, :n, 'service', 'active') "
                    "RETURNING CAST(id AS text)"
                ),
                {"t": tenant_id, "n": display_name},
            ).scalar_one()
        )
        conn.execute(
            text(
                "INSERT INTO user_identities "
                "(issuer, subject, tenant_id, user_id, kind, client_id) "
                "VALUES (:i, :s, CAST(:t AS uuid), CAST(:u AS uuid), 'service', :c)"
            ),
            {"i": issuer, "s": subject, "t": tenant_id, "u": user_id, "c": client_id},
        )
        set_roles(conn, tenant_id, user_id, roles, ())
    return user_id


def open_sessions(
    engine: Engine, tenant: str, email: str, now: datetime | None = None
) -> list[Any]:
    with engine.connect() as conn:
        tenant_id = resolve_tenant(conn, tenant)
        person = _person(conn, tenant_id, email)
        if person is None:
            raise AdminError(f"no person with the email {email!r} in this tenant")
        return list(
            conn.execute(
                text(
                    "SELECT created_at, last_used_at, expires_at FROM sessions "
                    "WHERE user_id = CAST(:u AS uuid) AND revoked_at IS NULL AND expires_at > :now "
                    "ORDER BY created_at"
                ),
                {"u": person.user_id, "now": now or utc_now()},
            ).all()
        )


def prune(engine: Engine, *, older_than: timedelta, now: datetime | None = None) -> tuple[int, int]:
    """Deletes used or expired sign-in requests, and ended sessions, older than `older_than`."""
    cutoff = (now or utc_now()) - older_than
    with engine.begin() as conn:
        sign_ins = conn.execute(
            text("DELETE FROM oidc_sign_ins WHERE expires_at < :c"), {"c": cutoff}
        ).rowcount
        sessions = conn.execute(
            text(
                "DELETE FROM sessions WHERE expires_at < :c "
                "OR (revoked_at IS NOT NULL AND revoked_at < :c)"
            ),
            {"c": cutoff},
        ).rowcount
    return int(sign_ins), int(sessions)


def integrity_problems(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return [r[0] for r in conn.execute(text("SELECT * FROM identity_integrity_problems()"))]
