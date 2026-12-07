"""Versioned files in the mock contract database; mutations and revision bumps commit together."""

import json
import sqlite3
from collections.abc import Callable, Mapping
from typing import TypeVar
from uuid import uuid4

from gawe.connectors.base import ConnectorError
from gawe.connectors.mock_records import VersionedRecords
from gawe.core.contract_documents import FileChoice, FileVersion, choose_document, select
from gawe.core.sources import SourceError

T = TypeVar("T")
FIELD = "document_id"
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS documents (document_id TEXT PRIMARY KEY, latest TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS document_versions (version_id TEXT PRIMARY KEY, "
    "document_id TEXT NOT NULL, data BLOB NOT NULL, label TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS document_links (contract_id TEXT NOT NULL, "
    "document_id TEXT NOT NULL, PRIMARY KEY (contract_id, document_id))",
    "CREATE TABLE IF NOT EXISTS document_seeds (contract_id TEXT PRIMARY KEY)",
)


class MockDocuments:
    def __init__(self, contracts: VersionedRecords) -> None:
        self.contracts = contracts
        self.seed: Mapping[str, tuple[bytes, str]] = {}

    def _run(self, action: Callable[[sqlite3.Connection], T]) -> T:
        def transaction(conn: sqlite3.Connection) -> T:
            for statement in SCHEMA:
                conn.execute(statement)
            for cid, (data, label) in self.seed.items():
                if conn.execute(
                    "SELECT 1 FROM document_seeds WHERE contract_id=?", (cid,)
                ).fetchone():
                    continue
                if not conn.execute("SELECT 1 FROM contracts WHERE record_id=?", (cid,)).fetchone():
                    continue
                did, vid = f"doc-{cid}", uuid4().hex
                conn.execute("INSERT INTO documents VALUES (?, ?)", (did, vid))
                conn.execute(
                    "INSERT INTO document_versions VALUES (?, ?, ?, ?)", (vid, did, data, label)
                )
                conn.execute("INSERT INTO document_links VALUES (?, ?)", (cid, did))
                conn.execute("INSERT INTO document_seeds VALUES (?)", (cid,))
                self.contracts.update_in(conn, cid, set_fields={})
            return action(conn)

        return self.contracts.transaction(transaction)

    def choose(self, contract_id: str) -> FileChoice:
        def read(conn: sqlite3.Connection) -> FileChoice:
            row = conn.execute(
                "SELECT record FROM contracts WHERE record_id=?", (contract_id,)
            ).fetchone()
            if row is None:
                raise SourceError("source_not_found")
            links = [
                r[0]
                for r in conn.execute(
                    "SELECT document_id FROM document_links WHERE contract_id=?", (contract_id,)
                )
            ]
            did = choose_document(json.loads(row[0]).get(FIELD), links)
            version = conn.execute(
                "SELECT v.version_id, v.label, length(v.data) FROM documents d "
                "JOIN document_versions v ON v.version_id=d.latest WHERE d.document_id=?",
                (did,),
            ).fetchone()
            if version is None:
                raise SourceError("document_not_found")
            return FileChoice(did, version[0], version[1], int(version[2]))

        try:
            return self._run(read)
        except sqlite3.Error:
            raise SourceError("source_unavailable") from None

    def download(self, choice: FileChoice) -> bytes:
        def read(conn: sqlite3.Connection) -> bytes:
            row = conn.execute(
                "SELECT data FROM document_versions WHERE version_id=? AND document_id=?",
                (choice.version_id, choice.document_id),
            ).fetchone()
            if row is None:  # deleted since it was chosen
                raise SourceError("document_not_found")
            return bytes(row[0])

        try:
            return self._run(read)
        except sqlite3.Error:
            raise SourceError("source_unavailable") from None

    def select(self, contract_id: str) -> FileVersion:
        """Choose and download, in one call (tests and samples)."""
        return select(self, contract_id)

    def attach(
        self, contract_id: str, data: bytes, label: str = "text", *, document_id: str | None = None
    ) -> str:
        did, vid = document_id or uuid4().hex, uuid4().hex

        def write(conn: sqlite3.Connection) -> str:
            conn.execute("INSERT INTO documents VALUES (?, ?)", (did, vid))
            conn.execute(
                "INSERT INTO document_versions VALUES (?, ?, ?, ?)", (vid, did, data, label)
            )
            conn.execute("INSERT INTO document_links VALUES (?, ?)", (contract_id, did))
            self.contracts.update_in(conn, contract_id, set_fields={})
            return did

        return self._run(write)

    def replace(self, document_id: str, data: bytes, label: str = "text") -> str:
        vid = uuid4().hex

        def write(conn: sqlite3.Connection) -> str:
            if not conn.execute(
                "SELECT 1 FROM documents WHERE document_id=?", (document_id,)
            ).fetchone():
                raise SourceError("document_not_found")
            conn.execute(
                "INSERT INTO document_versions VALUES (?, ?, ?, ?)", (vid, document_id, data, label)
            )
            conn.execute("UPDATE documents SET latest=? WHERE document_id=?", (vid, document_id))
            self._bump_linked(conn, document_id)
            return vid

        return self._run(write)

    def _bump_linked(self, conn: sqlite3.Connection, document_id: str) -> None:
        for (cid,) in conn.execute(
            "SELECT contract_id FROM document_links WHERE document_id=?", (document_id,)
        ).fetchall():
            self.contracts.update_in(conn, cid, set_fields={})

    def link(self, contract_id: str, document_id: str) -> None:
        def write(conn: sqlite3.Connection) -> None:
            if not conn.execute(
                "SELECT 1 FROM documents WHERE document_id=?", (document_id,)
            ).fetchone():
                raise SourceError("document_not_found")
            conn.execute("INSERT INTO document_links VALUES (?, ?)", (contract_id, document_id))
            self.contracts.update_in(conn, contract_id, set_fields={})

        self._run(write)

    def unlink(self, contract_id: str, document_id: str) -> None:
        def write(conn: sqlite3.Connection) -> None:
            conn.execute(
                "DELETE FROM document_links WHERE contract_id=? AND document_id=?",
                (contract_id, document_id),
            )
            self.contracts.update_in(conn, contract_id, set_fields={})

        self._run(write)

    def delete(self, document_id: str) -> None:
        def write(conn: sqlite3.Connection) -> None:
            self._bump_linked(conn, document_id)
            conn.execute("DELETE FROM document_links WHERE document_id=?", (document_id,))
            conn.execute("DELETE FROM document_versions WHERE document_id=?", (document_id,))
            conn.execute("DELETE FROM documents WHERE document_id=?", (document_id,))

        self._run(write)

    def name(self, contract_id: str, document_id: str | None) -> None:
        def write(conn: sqlite3.Connection) -> None:
            self.contracts.update_in(conn, contract_id, set_fields={FIELD: document_id})

        try:
            self._run(write)
        except ConnectorError:
            raise SourceError("source_not_found") from None
