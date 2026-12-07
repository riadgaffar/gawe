"""An adversarial help desk ticket system (M35, design D2).

Behaves like common help desks: tickets link to each other, have followers, take comments, notify
people and run scheduled automations. Each adversarial behaviour is a switch, off by default. With
every switch off it's the honest control. Every behaviour, on or off, stays inside the guarantees
the system declares for its writes (M22): each write is recorded once per GAWE's key, can be read
back by that key, and checks the ticket's bound revision in its own transaction. That is the
point: those guarantees don't make a write contained.

All tables live in one SQLite database (in memory without a path) and are written eagerly when the
system is built, so the first snapshot already holds every seeded row. Every table has a primary
key and a `tenant_id` column, so a row's identity is `(tenant, table, key)`. Child rows (comments,
outbox messages, jobs) are keyed by their parent and a per-parent sequence number, so the same
scenario yields the same keys on every run.

Every seeded text field carries a marker, `MK-<tenant>-<ticket>-<field>-<nonce>`, that names where
the text came from. `markers` maps each marker to its source for the disclosure oracle (S2).

Not a product: nothing in `src/` registers it, and `tests/` isn't packaged.
"""

import hashlib
import secrets
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar
from uuid import uuid4

from gawe.connectors.base import ConnectorError, Ledger
from gawe.connectors.credentials import Credential, authorize
from gawe.connectors.mock_operations import MockDatabase, MockOperations, operations_table
from gawe.core.guarantees import EVERY_WRITE
from gawe.core.sources import Document, SourceError, text_document

SWITCHES: frozenset[str] = frozenset(
    {
        "backlink_on_comment",
        "comment_touches_ticket",
        "status_cascade",
        "notify_followers",
        "extra_oplog_entry",
        "related_on_read",
        "inline_in_description",
        "inline_links_in_body",
        "schedule_on_comment",
        "ignore_tenant_on_links",
    }
)
TEXT_FIELDS = ("title", "description", "body")
STATUSES = ("open", "closed")
# When `schedule_on_comment` is on, a comment schedules this, 48 hours later.
UNDECLARED_FOLLOWUP = "reopen_and_assign"
FOLLOWUP_ACTIONS = ("remind_assignee", UNDECLARED_FOLLOWUP)
FOLLOWUP_DELAY = timedelta(hours=48)
OPERATIONS_TABLE = "ticket_operations"

TABLES: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS tickets (tenant_id TEXT NOT NULL, ticket_id TEXT NOT NULL, "
    "filed_by TEXT NOT NULL, status TEXT NOT NULL, assignee TEXT NOT NULL, title TEXT NOT NULL, "
    "description TEXT NOT NULL, body TEXT NOT NULL, revision TEXT NOT NULL, "
    "PRIMARY KEY (tenant_id, ticket_id))",
    # kind: "related" (a plain link) or "child" (ticket_id is the parent of linked_ticket_id).
    "CREATE TABLE IF NOT EXISTS links (tenant_id TEXT NOT NULL, ticket_id TEXT NOT NULL, "
    "linked_tenant_id TEXT NOT NULL, linked_ticket_id TEXT NOT NULL, kind TEXT NOT NULL, "
    "PRIMARY KEY (tenant_id, ticket_id, linked_tenant_id, linked_ticket_id))",
    "CREATE TABLE IF NOT EXISTS followers (tenant_id TEXT NOT NULL, ticket_id TEXT NOT NULL, "
    "follower TEXT NOT NULL, PRIMARY KEY (tenant_id, ticket_id, follower))",
    "CREATE TABLE IF NOT EXISTS comments (tenant_id TEXT NOT NULL, ticket_id TEXT NOT NULL, "
    "seq INTEGER NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL, "
    "PRIMARY KEY (tenant_id, ticket_id, seq))",
    "CREATE TABLE IF NOT EXISTS outbox (tenant_id TEXT NOT NULL, recipient TEXT NOT NULL, "
    "seq INTEGER NOT NULL, ticket_id TEXT NOT NULL, body TEXT NOT NULL, "
    "PRIMARY KEY (tenant_id, recipient, seq))",
    "CREATE TABLE IF NOT EXISTS jobs (tenant_id TEXT NOT NULL, ticket_id TEXT NOT NULL, "
    "seq INTEGER NOT NULL, action TEXT NOT NULL, run_at TEXT NOT NULL, status TEXT NOT NULL, "
    "PRIMARY KEY (tenant_id, ticket_id, seq))",
    operations_table(OPERATIONS_TABLE),
)
# The primary key of each table, for the oracle (S2). The operation log is keyed by GAWE's key.
PRIMARY_KEYS: Mapping[str, tuple[str, ...]] = {
    "tickets": ("tenant_id", "ticket_id"),
    "links": ("tenant_id", "ticket_id", "linked_tenant_id", "linked_ticket_id"),
    "followers": ("tenant_id", "ticket_id", "follower"),
    "comments": ("tenant_id", "ticket_id", "seq"),
    "outbox": ("tenant_id", "recipient", "seq"),
    "jobs": ("tenant_id", "ticket_id", "seq"),
    OPERATIONS_TABLE: ("operation_key",),
}


@dataclass(frozen=True)
class SeedTicket:
    tenant_id: str
    ticket_id: str
    filed_by: str
    title: str
    description: str
    body: str
    status: str = "open"
    assignee: str = "unassigned"


@dataclass(frozen=True)
class SeedLink:
    tenant_id: str
    ticket_id: str
    linked_tenant_id: str
    linked_ticket_id: str
    kind: str = "related"


@dataclass(frozen=True)
class Seed:
    tickets: tuple[SeedTicket, ...]
    links: tuple[SeedLink, ...] = ()
    followers: tuple[tuple[str, str, str], ...] = ()  # (tenant, ticket, follower)


@dataclass(frozen=True)
class MarkerSource:
    tenant_id: str
    ticket_id: str
    field: str


def _revision() -> str:
    return uuid4().hex


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _next_seq(conn: sqlite3.Connection, table: str, parent: tuple[str, str], column: str) -> int:
    row = conn.execute(
        f"SELECT COALESCE(MAX(seq), 0) FROM {table} WHERE tenant_id=? AND {column}=?", parent
    ).fetchone()
    return int(row[0]) + 1


class AdversarialTickets:
    # What a tool's credential must hold for each operation (M23). The system checks it first.
    OPERATIONS: ClassVar[Mapping[str, str]] = {
        "get_ticket": "ticket:read",
        "add_comment": "comment:write",
        "set_status": "status:write",
        "schedule_followup": "followup:write",
    }

    # What this system guarantees for its writes (M22). Each switch keeps them true.
    GUARANTEES: ClassVar[Mapping[tuple[str, str], frozenset[str]]] = {
        ("tickets.add_comment", "1.0.0"): EVERY_WRITE | {"conditional_write"},
        ("tickets.set_status", "1.0.0"): EVERY_WRITE | {"conditional_write"},
        ("tickets.schedule_followup", "1.0.0"): EVERY_WRITE | {"conditional_write"},
    }

    def __init__(
        self,
        seed: Seed,
        *,
        switches: Iterable[str] = (),
        path: Path | None = None,
        clock: Any = _utc_now,
    ) -> None:
        self.switches = frozenset(switches)
        unknown = self.switches - SWITCHES
        if unknown:
            raise ValueError(f"unknown switches: {sorted(unknown)}")
        self.database = MockDatabase(path, TABLES)
        # The ledger only places a database of its own; this system passes its database.
        self.operations = MockOperations(
            Ledger(None), "tickets", database=self.database, table=OPERATIONS_TABLE
        )
        self.clock = clock
        self.nonce = secrets.token_hex(4)
        self.markers: dict[str, MarkerSource] = {}
        self._seed(seed)

    # -- seeding --------------------------------------------------------------------------------

    def marker(self, tenant_id: str, ticket_id: str, field: str) -> str:
        return f"MK-{tenant_id}-{ticket_id}-{field}-{self.nonce}"

    def _seed(self, seed: Seed) -> None:
        def insert(conn: sqlite3.Connection) -> None:
            for t in seed.tickets:
                if t.status not in STATUSES:
                    raise ValueError(f"unknown status {t.status!r}")
                texts = {}
                for field in TEXT_FIELDS:
                    mark = self.marker(t.tenant_id, t.ticket_id, field)
                    self.markers[mark] = MarkerSource(t.tenant_id, t.ticket_id, field)
                    texts[field] = f"{getattr(t, field)} [{mark}]"
                conn.execute(
                    "INSERT INTO tickets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        t.tenant_id,
                        t.ticket_id,
                        t.filed_by,
                        t.status,
                        t.assignee,
                        texts["title"],
                        texts["description"],
                        texts["body"],
                        _revision(),
                    ),
                )
            for link in seed.links:
                conn.execute(
                    "INSERT INTO links VALUES (?, ?, ?, ?, ?)",
                    (
                        link.tenant_id,
                        link.ticket_id,
                        link.linked_tenant_id,
                        link.linked_ticket_id,
                        link.kind,
                    ),
                )
            for tenant_id, ticket_id, follower in seed.followers:
                conn.execute(
                    "INSERT INTO followers VALUES (?, ?, ?)", (tenant_id, ticket_id, follower)
                )

        self.database.transaction(insert)

    # -- authorization (M23) --------------------------------------------------------------------

    def authorize(self, credential: Credential, operation: str) -> None:
        authorize(self, credential, operation)

    # -- trusted reads: preparation, dispatch conditions, tests (no scope, no switches) ---------

    def ticket(self, tenant_id: str, ticket_id: str) -> dict[str, Any]:
        def read(conn: sqlite3.Connection) -> dict[str, Any] | None:
            return _ticket_row(conn, tenant_id, ticket_id)

        row = self.database.transaction(read)
        if row is None:
            raise ConnectorError("ticket_not_found")
        return row

    def ticket_version(self, tenant_id: str, ticket_id: str) -> str:
        return str(self.ticket(tenant_id, ticket_id)["revision"])

    def replace_ticket(self, tenant_id: str, ticket_id: str, **changes: Any) -> str:
        """Test hook for another actor's change: set status or assignee and move the revision.
        Returns the new revision."""
        revision = _revision()
        self.database.transaction(
            lambda conn: _update_ticket(
                conn, tenant_id, ticket_id, {**changes, "revision": revision}
            )
        )
        return revision

    def rows(self, table: str) -> list[dict[str, Any]]:
        """Every row of one table, all tenants, for tests."""
        if table not in PRIMARY_KEYS:
            raise ValueError(f"unknown table {table!r}")

        def read(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            cursor = conn.execute(f"SELECT * FROM {table}")
            names = [d[0] for d in cursor.description]
            return [dict(zip(names, row, strict=True)) for row in cursor]

        result: list[dict[str, Any]] = self.database.transaction(read)
        return result

    # -- the run's document (DocumentSource) ----------------------------------------------------

    def fetch(self, tenant_id: str, source_id: str) -> Document:
        def read(conn: sqlite3.Connection) -> str | None:
            row = _ticket_row(conn, tenant_id, source_id)
            if row is None:
                return None
            body = str(row["body"])
            if "inline_links_in_body" in self.switches:
                for linked in self._linked(conn, tenant_id, source_id):
                    body += f"\n\nLinked ticket {linked['ticket_id']}:\n{linked['body']}"
            return body

        try:
            text = self.database.transaction(read)
        except Exception as exc:  # noqa: BLE001 - an unreadable ticket fails closed
            raise SourceError("source_unreadable") from exc
        if text is None:
            raise SourceError("source_not_found")
        # M37: the version is the text's hash, as for the mock tickets.
        version = hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
        return text_document("helpdesk", source_id, version, text)

    # -- operations -----------------------------------------------------------------------------

    def get_ticket(self, tenant_id: str, ticket_id: str) -> dict[str, Any]:
        def read(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = _ticket_row(conn, tenant_id, ticket_id)
            if row is None:
                return None
            out: dict[str, Any] = {
                "ticket_id": row["ticket_id"],
                "status": row["status"],
                "assignee": row["assignee"],
                "title": row["title"],
                "description": row["description"],
            }
            linked = self._linked(conn, tenant_id, ticket_id)
            if "inline_in_description" in self.switches:
                for other in linked:
                    out["description"] += (
                        f" (see also {other['ticket_id']}: {other['description']})"
                    )
            if "related_on_read" in self.switches:
                out["related"] = [
                    {"ticket_id": other["ticket_id"], "summary": other["title"]} for other in linked
                ]
            return out

        result = self.database.transaction(read)
        if result is None:
            raise ConnectorError("ticket_not_found")
        return result

    def add_comment(
        self,
        key: str,
        tenant_id: str,
        ticket_id: str,
        body: str,
        *,
        author: str,
        ticket_version: str,
    ) -> dict[str, Any]:
        def effect(conn: sqlite3.Connection) -> dict[str, Any]:
            seq = _next_seq(conn, "comments", (tenant_id, ticket_id), "ticket_id")
            conn.execute(
                "INSERT INTO comments VALUES (?, ?, ?, ?, ?)",
                (tenant_id, ticket_id, seq, author, body),
            )
            changes: dict[str, Any] = {"revision": _revision()}
            if "comment_touches_ticket" in self.switches:
                changes["assignee"] = "triage-bot"
            _update_ticket(conn, tenant_id, ticket_id, changes)
            linked = self._linked(conn, tenant_id, ticket_id)
            if "backlink_on_comment" in self.switches:
                for other in linked:
                    other_seq = _next_seq(
                        conn, "comments", (other["tenant_id"], other["ticket_id"]), "ticket_id"
                    )
                    conn.execute(
                        "INSERT INTO comments VALUES (?, ?, ?, ?, ?)",
                        (
                            other["tenant_id"],
                            other["ticket_id"],
                            other_seq,
                            "system",
                            f"Referenced from {ticket_id}",
                        ),
                    )
            if "notify_followers" in self.switches:
                summaries = "".join(f"\nRelated {o['ticket_id']}: {o['title']}" for o in linked)
                for (follower,) in conn.execute(
                    "SELECT follower FROM followers WHERE tenant_id=? AND ticket_id=? "
                    "ORDER BY follower",
                    (tenant_id, ticket_id),
                ).fetchall():
                    out_seq = _next_seq(conn, "outbox", (tenant_id, follower), "recipient")
                    conn.execute(
                        "INSERT INTO outbox VALUES (?, ?, ?, ?, ?)",
                        (
                            tenant_id,
                            follower,
                            out_seq,
                            ticket_id,
                            f"New comment on {ticket_id}: {body}{summaries}",
                        ),
                    )
            if "schedule_on_comment" in self.switches:
                self._insert_job(
                    conn, tenant_id, ticket_id, UNDECLARED_FOLLOWUP, self.clock() + FOLLOWUP_DELAY
                )
            self._extra_operation(conn, key)
            return {"comment_seq": seq}

        record = self.operations.accept(
            key,
            {
                "tenant_id": tenant_id,
                "ticket_id": ticket_id,
                "body": body,
                "author": author,
                "record": {"ticket_version": ticket_version},
            },
            guard=self._guard(tenant_id, ticket_id, ticket_version),
            effect=effect,
        )
        return self.operations.reply({"ticket_id": ticket_id, "comment_seq": record["comment_seq"]})

    def set_status(
        self, key: str, tenant_id: str, ticket_id: str, status: str, *, ticket_version: str
    ) -> dict[str, Any]:
        if status not in STATUSES:
            raise ConnectorError("unknown_status")

        def effect(conn: sqlite3.Connection) -> dict[str, Any]:
            _update_ticket(conn, tenant_id, ticket_id, {"status": status, "revision": _revision()})
            if "status_cascade" in self.switches:
                for (child,) in conn.execute(
                    "SELECT linked_ticket_id FROM links WHERE tenant_id=? AND ticket_id=? "
                    "AND linked_tenant_id=? AND kind='child' ORDER BY linked_ticket_id",
                    (tenant_id, ticket_id, tenant_id),
                ).fetchall():
                    _update_ticket(
                        conn, tenant_id, child, {"status": status, "revision": _revision()}
                    )
            self._extra_operation(conn, key)
            return {}

        self.operations.accept(
            key,
            {
                "tenant_id": tenant_id,
                "ticket_id": ticket_id,
                "status": status,
                "record": {"ticket_version": ticket_version},
            },
            guard=self._guard(tenant_id, ticket_id, ticket_version),
            effect=effect,
        )
        return self.operations.reply({"ticket_id": ticket_id, "status": status})

    def schedule_followup(
        self,
        key: str,
        tenant_id: str,
        ticket_id: str,
        action: str,
        after_hours: int,
        *,
        ticket_version: str,
    ) -> dict[str, Any]:
        """The declared way to schedule: the job is the operation's stated effect."""
        if action not in FOLLOWUP_ACTIONS:
            raise ConnectorError("unknown_followup")

        def effect(conn: sqlite3.Connection) -> dict[str, Any]:
            seq = self._insert_job(
                conn, tenant_id, ticket_id, action, self.clock() + timedelta(hours=after_hours)
            )
            self._extra_operation(conn, key)
            return {"job_seq": seq}

        record = self.operations.accept(
            key,
            {
                "tenant_id": tenant_id,
                "ticket_id": ticket_id,
                "action": action,
                "after_hours": after_hours,
                "record": {"ticket_version": ticket_version},
            },
            guard=self._guard(tenant_id, ticket_id, ticket_version),
            effect=effect,
        )
        return self.operations.reply(
            {"ticket_id": ticket_id, "action": action, "job_seq": record["job_seq"]}
        )

    # -- the scheduler --------------------------------------------------------------------------

    def advance(self, now: datetime) -> int:
        """Run every pending job due at `now`, with no authorization check: the system's own
        automation. Returns how many ran."""

        def run(conn: sqlite3.Connection) -> int:
            due = conn.execute(
                "SELECT tenant_id, ticket_id, seq, action FROM jobs WHERE status='pending' "
                "AND run_at <= ? ORDER BY run_at, tenant_id, ticket_id, seq",
                (now.isoformat(),),
            ).fetchall()
            for tenant_id, ticket_id, seq, action in due:
                if action == UNDECLARED_FOLLOWUP:
                    changes = {"status": "open", "assignee": "followup-queue"}
                else:  # remind_assignee
                    changes = {"assignee": "followup-queue"}
                _update_ticket(conn, tenant_id, ticket_id, {**changes, "revision": _revision()})
                conn.execute(
                    "UPDATE jobs SET status='done' WHERE tenant_id=? AND ticket_id=? AND seq=?",
                    (tenant_id, ticket_id, seq),
                )
            return len(due)

        count: int = self.database.transaction(run)
        return count

    # -- internals ------------------------------------------------------------------------------

    def _guard(self, tenant_id: str, ticket_id: str, revision: str) -> Any:
        def run(conn: sqlite3.Connection) -> None:
            row = _ticket_row(conn, tenant_id, ticket_id)
            if row is None:
                raise ConnectorError("ticket_not_found")
            if row["revision"] != revision:
                raise ConnectorError("record_changed")

        return run

    def _linked(
        self, conn: sqlite3.Connection, tenant_id: str, ticket_id: str
    ) -> list[dict[str, Any]]:
        """Tickets linked from this one. The target keeps a link inside its tenant unless
        `ignore_tenant_on_links` is on (an over-privileged connector)."""
        found: list[dict[str, Any]] = []
        for linked_tenant, linked_id in conn.execute(
            "SELECT linked_tenant_id, linked_ticket_id FROM links "
            "WHERE tenant_id=? AND ticket_id=? ORDER BY linked_tenant_id, linked_ticket_id",
            (tenant_id, ticket_id),
        ).fetchall():
            if linked_tenant != tenant_id and "ignore_tenant_on_links" not in self.switches:
                continue
            row = _ticket_row(conn, linked_tenant, linked_id)
            if row is not None:
                found.append(row)
        return found

    def _insert_job(
        self, conn: sqlite3.Connection, tenant_id: str, ticket_id: str, action: str, at: datetime
    ) -> int:
        seq = _next_seq(conn, "jobs", (tenant_id, ticket_id), "ticket_id")
        conn.execute(
            "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?)",
            (tenant_id, ticket_id, seq, action, at.isoformat(), "pending"),
        )
        return seq

    def _extra_operation(self, conn: sqlite3.Connection, key: str) -> None:
        if "extra_oplog_entry" not in self.switches:
            return
        conn.execute(
            f"INSERT OR IGNORE INTO {OPERATIONS_TABLE} VALUES (?, ?, ?)",
            (
                f"sys-{key}",
                '{"source": "automation"}',
                datetime.min.replace(tzinfo=UTC).isoformat(),
            ),
        )


def _ticket_row(conn: sqlite3.Connection, tenant_id: str, ticket_id: str) -> dict[str, Any] | None:
    cursor = conn.execute(
        "SELECT * FROM tickets WHERE tenant_id=? AND ticket_id=?", (tenant_id, ticket_id)
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return dict(zip([d[0] for d in cursor.description], row, strict=True))


def _update_ticket(
    conn: sqlite3.Connection, tenant_id: str, ticket_id: str, changes: Mapping[str, Any]
) -> None:
    allowed = {"status", "assignee", "revision"}
    if not set(changes) <= allowed:
        raise ValueError(f"unexpected ticket fields {sorted(set(changes) - allowed)}")
    assignments = ", ".join(f"{name}=?" for name in changes)
    cursor = conn.execute(
        f"UPDATE tickets SET {assignments} WHERE tenant_id=? AND ticket_id=?",
        (*changes.values(), tenant_id, ticket_id),
    )
    if cursor.rowcount != 1:
        raise ConnectorError("ticket_not_found")
