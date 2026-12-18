"""Postgres people changes (M33). The app role records and settles changes here; only
`apply_people_change` (migration 0017) changes a person, under the tenant lock, and marks the
change applied. People changes exist only in OIDC mode, so there is no memory store (D9)."""

import uuid
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.types import Text

from gawe.auth.people_changes import (
    INVITE_PENDING,
    Attention,
    ChangeRequest,
    Member,
    PeopleChange,
    PeopleChangeRefused,
    Proposal,
    from_row,
    propose,
    run_id_for,
)
from gawe.core.governed import Fence
from gawe.db.bind import Bind, connection_for
from gawe.db.maintenance_store import lock_job

_REFUSED = "GP001"  # apply_people_change's refusals carry their code as the message
_END_STATES = frozenset({"rejected", "expired", "cancelled", "superseded", "refused"})

_COLUMNS = (
    "CAST(id AS text) AS id, CAST(tenant_id AS text) AS tenant_id, "
    "CAST(subject AS text) AS subject, email, kind, display_name, roles_added, roles_removed, "
    "needs_approval, base_revision, CAST(proposed_by AS text) AS proposed_by, source, "
    "CAST(run_id AS text) AS run_id, CAST(approval_id AS text) AS approval_id, state, code, "
    "created_at, settled_at"
)
_MEMBERS = text(
    "SELECT CAST(u.id AS text) AS user_id, u.kind, u.email, u.display_name, u.status, "
    "u.auth_revision AS revision, "
    "EXISTS (SELECT 1 FROM user_identities i WHERE i.user_id = u.id) AS linked, "
    "coalesce(array_agg(r.name ORDER BY r.name) FILTER (WHERE r.name IS NOT NULL), '{}') AS roles "
    "FROM users u LEFT JOIN user_roles ur ON ur.tenant_id = u.tenant_id AND ur.user_id = u.id "
    "LEFT JOIN roles r ON r.tenant_id = ur.tenant_id AND r.id = ur.role_id "
    "WHERE u.tenant_id = CAST(:tenant AS uuid) GROUP BY u.id ORDER BY u.created_at DESC, u.id"
)
_INSERT = text(
    "INSERT INTO people_changes (id, tenant_id, subject, email, kind, display_name, roles_added, "
    "roles_removed, base_revision, proposed_by, source, run_id) VALUES (CAST(:id AS uuid), "
    "CAST(:tenant AS uuid), CAST(:subject AS uuid), :email, :kind, :name, :added, :removed, "
    "CAST(:base AS bigint), CAST(:proposer AS uuid), 'api', CAST(:run AS uuid))"
).bindparams(bindparam("added", type_=ARRAY(Text)), bindparam("removed", type_=ARRAY(Text)))


def _uuid(value: str | None) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def _sqlstate(exc: DBAPIError) -> str | None:
    return getattr(exc.orig, "sqlstate", None)


def lock_tenant(conn: Connection, tenant_id: str) -> None:
    """D4's tenant lock, taken first by every people change, from the API or an operator."""
    conn.execute(text("SELECT people_lock_tenant(CAST(:t AS uuid))"), {"t": tenant_id})


def members(conn: Connection, tenant_id: str) -> list[Member]:
    rows = conn.execute(_MEMBERS, {"tenant": tenant_id}).mappings().all()
    return [
        Member(
            user_id=row["user_id"],
            kind=row["kind"],
            email=row["email"],
            display_name=row["display_name"],
            status=row["status"],
            linked=bool(row["linked"]),
            roles=frozenset(row["roles"]),
            revision=int(row["revision"]),
        )
        for row in rows
    ]


def governing_pair(conn: Connection, tenant_id: str) -> bool:
    """The database's own answer (the same query the function uses)."""
    return bool(
        conn.execute(
            text("SELECT people_governing_pair(CAST(:t AS uuid))"), {"t": tenant_id}
        ).scalar_one()
    )


class PostgresPeopleChanges:
    def __init__(self, bind: Bind) -> None:
        self._bind = bind

    # -- the roles that can be granted ---------------------------------------------------

    def set_grantable_roles(self, tenant_id: str, names: Iterable[str]) -> None:
        """Rewrites the tenant's list (at startup, from `known_roles`)."""
        with connection_for(self._bind) as conn:
            conn.execute(
                text("SELECT people_set_grantable_roles(CAST(:t AS uuid), :names)").bindparams(
                    bindparam("names", type_=ARRAY(Text))
                ),
                {"t": tenant_id, "names": sorted(set(names))},
            )

    def grantable_roles(self, tenant_id: str) -> frozenset[str]:
        with connection_for(self._bind) as conn:
            rows = conn.execute(
                text("SELECT name FROM grantable_roles WHERE tenant_id = CAST(:t AS uuid)"),
                {"t": tenant_id},
            ).all()
        return frozenset(r[0] for r in rows)

    # -- reading -------------------------------------------------------------------------

    def members(self, tenant_id: str) -> list[Member]:
        with connection_for(self._bind) as conn:
            return members(conn, tenant_id)

    def get(self, tenant_id: str, change_id: str, *, locked: bool = False) -> PeopleChange | None:
        """`locked` reads under the tenant lock (M39 D6): an apply that held it has finished."""
        cid = _uuid(change_id)
        if cid is None:
            return None
        with connection_for(self._bind) as conn:
            if locked:
                lock_tenant(conn, tenant_id)
            row = (
                conn.execute(
                    text(
                        f"SELECT {_COLUMNS} FROM people_changes "
                        "WHERE tenant_id = CAST(:t AS uuid) AND id = CAST(:id AS uuid)"
                    ),
                    {"t": tenant_id, "id": cid},
                )
                .mappings()
                .first()
            )
        return None if row is None else from_row(row)

    def list(
        self,
        tenant_id: str,
        *,
        subject: str | None = None,
        state: str | None = None,
        limit: int = 200,
    ) -> Sequence[PeopleChange]:
        where = ["tenant_id = CAST(:t AS uuid)"]
        params: dict[str, Any] = {"t": tenant_id, "limit": max(1, min(limit, 500))}
        if subject is not None:
            params["subject"] = _uuid(subject)
            if params["subject"] is None:
                return []
            where.append("subject = CAST(:subject AS uuid)")
        if state is not None:
            where.append("state = :state")
            params["state"] = state
        with connection_for(self._bind) as conn:
            rows = (
                conn.execute(
                    text(
                        f"SELECT {_COLUMNS} FROM people_changes WHERE {' AND '.join(where)} "
                        "ORDER BY created_at DESC, id LIMIT :limit"
                    ),
                    params,
                )
                .mappings()
                .all()
            )
        return [from_row(r) for r in rows]

    def by_run(self, tenant_id: str, run_id: str) -> PeopleChange | None:
        """The change a people run applies: its run id is derived from the change's id."""
        rid = _uuid(run_id)
        if rid is None:
            return None
        with connection_for(self._bind) as conn:
            row = (
                conn.execute(
                    text(
                        f"SELECT {_COLUMNS} FROM people_changes "
                        "WHERE tenant_id = CAST(:t AS uuid) AND run_id = CAST(:r AS uuid)"
                    ),
                    {"t": tenant_id, "r": rid},
                )
                .mappings()
                .first()
            )
        return None if row is None else from_row(row)

    def applied_through(self, change_id: str) -> str | None:
        """The run whose step `apply` approved the change's recorded approval, or None: what the
        read-back compares with the run, so a change applied by another step disagrees."""
        with connection_for(self._bind) as conn:
            return conn.execute(
                text(
                    "SELECT CAST(s.run_id AS text) FROM people_changes c "
                    "JOIN approvals a ON a.id = c.approval_id JOIN steps s ON s.id = a.step_id "
                    "WHERE c.id = CAST(:id AS uuid) AND s.step_key = 'apply' "
                    "AND s.resolved_args ->> 'change_id' = c.id::text"
                ),
                {"id": change_id},
            ).scalar_one_or_none()

    def tenant_ids(self) -> Sequence[str]:
        with connection_for(self._bind) as conn:
            return [r[0] for r in conn.execute(text("SELECT CAST(id AS text) FROM tenants"))]

    def attention(self, now: datetime, *, orphan_before: datetime) -> Sequence[Attention]:
        """Open changes that need the sweep (D7): an orphan (no run, or an immediate change never
        applied), a run that ended without settling it, or an approval past its expiry while the
        run waits."""
        with connection_for(self._bind) as conn:
            rows = conn.execute(
                text(
                    "SELECT CAST(c.id AS text) AS change_id, "
                    "CAST(c.tenant_id AS text) AS tenant_id, "
                    "c.created_at, CAST(c.run_id AS text) AS run_id, CASE "
                    "  WHEN r.id IS NULL THEN 'orphan' "
                    "  WHEN r.status IN ('completed', 'failed', 'cancelled', 'denied', 'unknown') "
                    "    THEN 'ended' "
                    "  ELSE 'expired' END AS reason "
                    "FROM people_changes c LEFT JOIN runs r ON r.id = c.run_id "
                    "AND r.tenant_id = c.tenant_id "
                    "WHERE c.state = 'proposed' AND ("
                    "  (r.id IS NULL AND c.created_at < :orphan) "
                    "  OR r.status IN ('completed', 'failed', 'cancelled', 'denied', 'unknown') "
                    "  OR EXISTS (SELECT 1 FROM steps s JOIN approvals a ON a.step_id = s.id "
                    "     WHERE s.run_id = r.id AND s.step_key = 'apply' "
                    "     AND a.expires_at <= :now "
                    "     AND s.status IN ('awaiting_approval', 'approved'))) "
                    "ORDER BY c.created_at, c.id"
                ),
                {"now": now, "orphan": orphan_before},
            ).mappings()
            return [Attention(**row) for row in rows]

    def overdue(self, before: datetime) -> int:
        """Open changes whose approval expired before `before`: what a running sweep would have
        settled by now."""
        with connection_for(self._bind) as conn:
            return int(
                conn.execute(
                    text(
                        "SELECT count(DISTINCT c.id) FROM people_changes c "
                        "JOIN steps s ON s.run_id = c.run_id AND s.step_key = 'apply' "
                        "JOIN approvals a ON a.step_id = s.id "
                        "WHERE c.state = 'proposed' AND a.expires_at < :before"
                    ),
                    {"before": before},
                ).scalar_one()
            )

    # -- writing -------------------------------------------------------------------------

    def propose(
        self, tenant_id: str, proposer: str, request: ChangeRequest
    ) -> tuple[PeopleChange, Proposal]:
        """Checks the request against the tenant as it is now, under the tenant lock, and records
        it `proposed` with its base revision (none for a new invite) and, if it needs approval,
        its derived run id. Raises `PeopleChangeRefused`; nothing is recorded then."""
        change_id = str(uuid.uuid4())
        with connection_for(self._bind) as conn:
            lock_tenant(conn, tenant_id)
            proposal = propose(
                request,
                proposer=proposer,
                members=members(conn, tenant_id),
                grantable=self._grantable(conn, tenant_id),
            )
            try:
                with conn.begin_nested():
                    conn.execute(
                        _INSERT,
                        {
                            "id": change_id,
                            "tenant": tenant_id,
                            "subject": proposal.subject,
                            "email": proposal.email,
                            "kind": proposal.kind,
                            "name": proposal.display_name,
                            "added": list(proposal.add),
                            "removed": list(proposal.remove),
                            "base": proposal.base_revision,
                            "proposer": proposer,
                            "run": run_id_for(change_id) if proposal.needs_approval else None,
                        },
                    )
            except IntegrityError as exc:
                if "people_changes_open_invite" in str(exc.orig):
                    raise PeopleChangeRefused(
                        INVITE_PENDING, "an invite for that email is already waiting"
                    ) from None
                raise
            row = (
                conn.execute(
                    text(f"SELECT {_COLUMNS} FROM people_changes WHERE id = CAST(:id AS uuid)"),
                    {"id": change_id},
                )
                .mappings()
                .one()
            )
        return from_row(row), proposal

    def apply_immediate(self, change_id: str) -> int:
        """Applies a change that has no run (M33's immediate removals and disables) through the
        database function, with no fence: the function refuses a run-backed change called this
        way (`fence_required`). Returns the person's new revision, or raises
        `PeopleChangeRefused` with the function's code; the change is then still `proposed`
        and the caller settles it."""
        return self._call(change_id, None)

    def apply(self, change_id: str, *, fence: Fence, clock: Callable[[], datetime]) -> int:
        """Applies a run-backed change under its write intent's fence (M39 D6), in one
        transaction: the tenant lock, the intent's row lock, then the time, then the function,
        which checks the fence with that time and takes the tenant lock again (already held).
        A failed fence raises `PeopleChangeRefused("dispatch_fenced")`; nothing is applied."""
        return self._call(change_id, (fence, clock))

    def _call(self, change_id: str, fenced: tuple[Fence, Callable[[], datetime]] | None) -> int:
        try:
            with connection_for(self._bind) as conn, conn.begin_nested():
                if fenced is None:
                    return int(
                        conn.execute(
                            text("SELECT apply_people_change(CAST(:id AS uuid))"),
                            {"id": change_id},
                        ).scalar_one()
                    )
                fence, clock = fenced
                tenant = conn.execute(
                    text("SELECT CAST(tenant_id AS text) FROM people_changes "
                         "WHERE id = CAST(:id AS uuid)"),
                    {"id": change_id},
                ).scalar_one_or_none()  # fmt: skip
                if tenant is not None:
                    lock_tenant(conn, tenant)
                lock_job(conn, fence.job_id)
                return int(
                    conn.execute(
                        text(
                            "SELECT apply_people_change(CAST(:id AS uuid), :job, :owner, "
                            "CAST(:generation AS integer), :now)"
                        ),
                        {
                            "id": change_id,
                            "job": fence.job_id,
                            "owner": fence.lease_owner,
                            "generation": fence.generation,
                            "now": clock(),
                        },
                    ).scalar_one()
                )
        except DBAPIError as exc:
            if _sqlstate(exc) == _REFUSED:
                diag = getattr(exc.orig, "diag", None)
                code = getattr(diag, "message_primary", None) or "refused"
                raise PeopleChangeRefused(code) from None
            raise

    def settle(self, change_id: str, state: str, code: str | None = None) -> bool:
        """Moves a proposed change to an end state other than `applied`. False if it had
        already settled (the row's trigger refuses any move out of an end state)."""
        if state not in _END_STATES:
            raise ValueError(f"a change is settled {sorted(_END_STATES)}, not {state!r}")
        with connection_for(self._bind) as conn:
            done = conn.execute(
                text(
                    "UPDATE people_changes SET state = :state, code = :code, settled_at = now() "
                    "WHERE id = CAST(:id AS uuid) AND state = 'proposed'"
                ),
                {"id": change_id, "state": state, "code": code},
            )
        return bool(done.rowcount)

    @staticmethod
    def _grantable(conn: Connection, tenant_id: str) -> frozenset[str]:
        rows = conn.execute(
            text("SELECT name FROM grantable_roles WHERE tenant_id = CAST(:t AS uuid)"),
            {"t": tenant_id},
        ).all()
        return frozenset(r[0] for r in rows)
