"""GAWE sessions in Postgres (design D2).

A session token is `gs_` and 256 random bits; only its SHA-256 hash is stored. Every request
checks, in one query: the session isn't revoked, it's before its absolute expiry, its last use is
within the idle limit, and its user is an active person. So disabling a user stops their next
request whether or not revoking their sessions won any race.

`last_used_at` is written at most once a minute per session, so the idle limit can end a session
up to a minute early, never late. Times come from the caller's clock, so tests can move time.
"""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection, Engine, text

from gawe.auth.bearer import BearerKind, classify, new_session_token

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SessionPolicy:
    absolute: timedelta = timedelta(hours=1)
    idle: timedelta = timedelta(minutes=30)
    touch_every: timedelta = timedelta(minutes=1)

    def __post_init__(self) -> None:
        if self.absolute <= timedelta(0) or self.idle <= timedelta(0):
            raise ValueError("session lifetimes must be positive")
        if self.touch_every >= self.idle:
            raise ValueError("a session's use must be recorded more often than its idle limit")


@dataclass(frozen=True)
class OpenedSession:
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class SessionUser:
    tenant_id: str
    user_id: str
    expires_at: datetime  # the absolute end; the idle end moves with use


_CHECK = text(
    "SELECT CAST(s.tenant_id AS text) AS tenant_id, CAST(s.user_id AS text) AS user_id, "
    "s.expires_at, s.last_used_at "
    "FROM sessions s JOIN users u "
    "  ON u.tenant_id = s.tenant_id AND u.id = s.user_id AND u.kind = s.kind "
    "WHERE s.token_sha256 = :hash AND s.revoked_at IS NULL AND s.expires_at > :now "
    "  AND s.last_used_at > :idle_since AND u.status = 'active' AND u.kind = 'person'"
)
_TOUCH = text(
    "UPDATE sessions SET last_used_at = :now "
    "WHERE token_sha256 = :hash AND revoked_at IS NULL AND last_used_at < :touch_before"
)


class SessionStore:
    def __init__(
        self, engine: Engine, policy: SessionPolicy | None = None, clock: Clock = utc_now
    ) -> None:
        self._engine = engine
        self.policy = policy or SessionPolicy()
        self._clock = clock

    def now(self) -> datetime:
        return self._clock()

    def open(self, conn: Connection, tenant_id: str, user_id: str) -> OpenedSession:
        """Opens a session inside the caller's transaction (the sign-in that checked the user)."""
        now = self._clock()
        token = new_session_token()
        expires_at = now + self.policy.absolute
        conn.execute(
            text(
                "INSERT INTO sessions (token_sha256, tenant_id, user_id, created_at, "
                "last_used_at, expires_at) VALUES (:hash, CAST(:tenant AS uuid), "
                "CAST(:user AS uuid), :now, :now, :expires)"
            ),
            {
                "hash": token_hash(token),
                "tenant": tenant_id,
                "user": user_id,
                "now": now,
                "expires": expires_at,
            },
        )
        return OpenedSession(token=token, expires_at=expires_at)

    def check(self, token: str | None, *, touch: bool = True) -> SessionUser | None:
        """The session's user if it is usable now, else None. `touch` records the use (a
        request); an open stream's recheck passes False, so keeping a stream open isn't use."""
        if classify(token) is not BearerKind.SESSION or token is None:
            return None
        now = self._clock()
        digest = token_hash(token)
        with self._engine.begin() as conn:
            row = (
                conn.execute(
                    _CHECK, {"hash": digest, "now": now, "idle_since": now - self.policy.idle}
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            if touch and row["last_used_at"] < now - self.policy.touch_every:
                conn.execute(
                    _TOUCH,
                    {"hash": digest, "now": now, "touch_before": now - self.policy.touch_every},
                )
        return SessionUser(row["tenant_id"], row["user_id"], row["expires_at"])

    def revoke(self, token: str | None) -> bool:
        """Sign-out. True if a session was open."""
        if classify(token) is not BearerKind.SESSION or token is None:
            return False
        with self._engine.begin() as conn:
            done = conn.execute(
                text(
                    "UPDATE sessions SET revoked_at = :now "
                    "WHERE token_sha256 = :hash AND revoked_at IS NULL"
                ),
                {"hash": token_hash(token), "now": self._clock()},
            )
        return bool(done.rowcount)


def revoke_user_sessions(conn: Connection, user_id: str, now: datetime) -> int:
    """Revokes every open session of a user, inside the caller's transaction."""
    result: Any = conn.execute(
        text(
            "UPDATE sessions SET revoked_at = :now "
            "WHERE user_id = CAST(:user AS uuid) AND revoked_at IS NULL"
        ),
        {"user": user_id, "now": now},
    )
    return int(result.rowcount)
