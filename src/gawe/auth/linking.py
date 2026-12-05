"""Signing a person in from a checked ID token, and finding a registered service (design D5, D7).

**First sign-in** links an invite to the provider's user, in one READ COMMITTED transaction:
1. lock the invited person by tenant and `lower(email)` (`FOR UPDATE`);
2. move them from invited to active, only if still invited. If no row changes, someone got there
   first while this sign-in waited on the lock: look up (issuer, subject) again, and carry on as
   an ordinary sign-in only if it now names this same, active person; otherwise refuse;
3. insert the link. A unique violation rolls everything back. On (issuer, subject) GAWE retries
   once as an ordinary sign-in; on the user (another subject claimed the invite) it refuses;
4. open the session.

**An ordinary sign-in** finds the link by (issuer, subject), locks the person
`FOR NO KEY UPDATE` requiring status active, stores the name from the ID token if it has a
usable one that differs (M36), and opens the session, all in the same transaction.

The lock is `FOR NO KEY UPDATE`, not `FOR SHARE` (M36 D3): two sign-ins of one person would both
hold a share lock and then both try to write the name, and Postgres would end one as a deadlock.
Now they run one after the other. The session row's foreign key check takes `FOR KEY SHARE`,
which doesn't conflict.

Disabling locks the row `FOR UPDATE`, which conflicts with this lock, so it and a sign-in run one
after the other: if it commits first, the waiting sign-in re-reads the row (Postgres re-checks
the condition on the newest row after a lock wait) and stops; if the sign-in commits first,
disabling revokes the new session.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

from gawe.auth.sessions import SessionStore


class SignInRefused(Exception):
    """A sign-in or service token is refused. `code` is one of a fixed set; never a value."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SignedIn:
    tenant_id: str
    user_id: str
    session_token: str
    expires_at: datetime
    linked_now: bool


@dataclass(frozen=True)
class ServiceUser:
    tenant_id: str
    user_id: str


_IDENTITY_PKEY = "user_identities_pkey"
_IDENTITY_ONE_PER_USER = "user_identities_one_per_user"


def _constraint(exc: IntegrityError) -> str | None:
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def _linked_user(conn: Connection, issuer: str, subject: str) -> Any:
    return (
        conn.execute(
            text(
                "SELECT CAST(user_id AS text) AS user_id, CAST(tenant_id AS text) AS tenant_id, "
                "kind, client_id FROM user_identities WHERE issuer = :iss AND subject = :sub"
            ),
            {"iss": issuer, "sub": subject},
        )
        .mappings()
        .first()
    )


def _ordinary(
    conn: Connection,
    sessions: SessionStore,
    tenant_id: str,
    user_id: str,
    name: str | None,
    *,
    linked_now: bool,
) -> SignedIn:
    active = conn.execute(
        text(
            "SELECT 1 FROM users WHERE tenant_id = CAST(:tenant AS uuid) "
            "AND id = CAST(:user AS uuid) AND kind = 'person' AND status = 'active' "
            "FOR NO KEY UPDATE"
        ),
        {"tenant": tenant_id, "user": user_id},
    ).first()
    if active is None:
        raise SignInRefused("not_active")
    if name is not None:
        # Written only when it differs, so an unchanged name costs no row version.
        conn.execute(
            text(
                "UPDATE users SET display_name = :name WHERE id = CAST(:user AS uuid) "
                "AND display_name IS DISTINCT FROM :name"
            ),
            {"name": name, "user": user_id},
        )
    opened = sessions.open(conn, tenant_id, user_id)
    return SignedIn(tenant_id, user_id, opened.token, opened.expires_at, linked_now)


def _known(
    conn: Connection, sessions: SessionStore, tenant_id: str, link: Any, name: str | None
) -> SignedIn:
    if link["tenant_id"] != tenant_id or link["kind"] != "person":
        raise SignInRefused("not_a_person")
    return _ordinary(conn, sessions, tenant_id, link["user_id"], name, linked_now=False)


def sign_in_person(
    engine: Engine,
    sessions: SessionStore,
    *,
    tenant_id: str,
    issuer: str,
    subject: str,
    email: str | None,
    email_verified: bool,
    name: str | None = None,
) -> SignedIn:
    """Signs in the person behind a checked ID token, linking their invite the first time.

    `name` must already have passed `gawe.auth.names.check_name`; None leaves the stored name."""
    try:
        with engine.begin() as conn:
            link = _linked_user(conn, issuer, subject)
            if link is not None:
                return _known(conn, sessions, tenant_id, link, name)
            return _first_sign_in(
                conn, sessions, tenant_id, issuer, subject, email, email_verified, name
            )
    except IntegrityError as exc:
        if _constraint(exc) != _IDENTITY_PKEY:
            if _constraint(exc) == _IDENTITY_ONE_PER_USER:
                raise SignInRefused("already_linked") from None
            raise
    # A parallel first sign-in by the same person linked them; this one is now ordinary.
    with engine.begin() as conn:
        link = _linked_user(conn, issuer, subject)
        if link is None:
            raise SignInRefused("not_invited")
        return _known(conn, sessions, tenant_id, link, name)


def _first_sign_in(
    conn: Connection,
    sessions: SessionStore,
    tenant_id: str,
    issuer: str,
    subject: str,
    email: str | None,
    email_verified: bool,
    name: str | None,
) -> SignedIn:
    if not email or not email_verified:
        raise SignInRefused("email_unverified")
    person = (
        conn.execute(
            text(
                "SELECT CAST(id AS text) AS id FROM users WHERE tenant_id = CAST(:tenant AS uuid) "
                "AND lower(email) = lower(:email) AND kind = 'person' FOR UPDATE"
            ),
            {"tenant": tenant_id, "email": email},
        )
        .mappings()
        .first()
    )
    if person is None:
        raise SignInRefused("not_invited")
    user_id = person["id"]
    moved = conn.execute(
        text(
            "UPDATE users SET status = 'active' "
            "WHERE id = CAST(:user AS uuid) AND status = 'invited'"
        ),
        {"user": user_id},
    )
    if not moved.rowcount:
        # Lost the race, or they weren't invited: only the same person, now linked, carries on.
        link = _linked_user(conn, issuer, subject)
        if link is None or link["user_id"] != user_id:
            raise SignInRefused("not_invited")
        return _known(conn, sessions, tenant_id, link, name)
    conn.execute(
        text(
            "INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind) "
            "VALUES (:iss, :sub, CAST(:tenant AS uuid), CAST(:user AS uuid), 'person')"
        ),
        {"iss": issuer, "sub": subject, "tenant": tenant_id, "user": user_id},
    )
    return _ordinary(conn, sessions, tenant_id, user_id, name, linked_now=True)


def find_service(engine: Engine, *, issuer: str, subject: str, client_id: str) -> ServiceUser:
    """The active service registered for (issuer, subject) with this client, or refused.

    This, not the token's type, is what tells a script from a person: a person's (issuer,
    subject) is registered as a person, and an identity has exactly one kind."""
    with engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    "SELECT CAST(i.tenant_id AS text) AS tenant_id, "
                    "CAST(i.user_id AS text) AS user_id, i.client_id, u.status "
                    "FROM user_identities i JOIN users u "
                    "  ON u.tenant_id = i.tenant_id AND u.id = i.user_id AND u.kind = i.kind "
                    "WHERE i.issuer = :iss AND i.subject = :sub AND i.kind = 'service'"
                ),
                {"iss": issuer, "sub": subject},
            )
            .mappings()
            .first()
        )
    if row is None:
        raise SignInRefused("not_a_service")
    if row["client_id"] != client_id:
        raise SignInRefused("client")
    if row["status"] != "active":
        raise SignInRefused("not_active")
    return ServiceUser(row["tenant_id"], row["user_id"])


def service_is_active(engine: Engine, tenant_id: str, user_id: str) -> bool:
    """For an open stream's recheck: the service user is still active."""
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT 1 FROM users WHERE tenant_id = CAST(:tenant AS uuid) "
                "AND id = CAST(:user AS uuid) AND kind = 'service' AND status = 'active'"
            ),
            {"tenant": tenant_id, "user": user_id},
        ).first()
    return row is not None
