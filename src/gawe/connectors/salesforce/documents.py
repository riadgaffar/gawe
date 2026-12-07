"""A contract's own file in Salesforce (M37 D8): chosen from its links, downloaded over REST.

- **Choosing** (D4) reads the Contract's record id and `Gawe_Document_Id__c`, its file links
  (`ContentDocumentLink`) and the chosen file's latest version (`ContentVersion`, id, size,
  type, checksum). No bytes: preparation calls only this, to compare with the run's reference.
- **Downloading** gets that exact version's `VersionData`, streamed and stopped past the file
  limit whatever size the org reported, and checks the bytes against the org's MD5.

Codes: the document codes for what's wrong with the contract's file; `source_not_found` for no
such contract; `source_unavailable` for anything about reaching or reading the org, which is never
the document's fault and stays out of coverage. That includes a file GAWE can see linked but
whose latest version it can't read: a sharing setting, not a missing file.

The file must be named in `Gawe_Document_Id__c` (decided by the owner on 2026-12-06): a link the
integration user can't see isn't returned at all, so without the name a contract with two files,
one hidden from GAWE, would look like it has one. Unnamed, a contract with files is refused
`document_not_named`. A named file GAWE can't see linked is refused `document_not_linked`.
"""

import hashlib
import re

from gawe.connectors.salesforce.client import SalesforceClient, SalesforceError, soql_literal
from gawe.core.contract_documents import FileChoice, choose_document
from gawe.core.documents import Limits
from gawe.core.sources import SourceError

SYSTEM = "salesforce"
DOCUMENT_FIELD = "Gawe_Document_Id__c"
_ID = re.compile(r"^[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?$")


def _resolve_named(named: object, linked: set[str]) -> str | None:
    """The named file as its 18-character id when it's linked; admins may paste the 15-character
    form, which is the 18-character id's first 15 (case-sensitive)."""
    if not isinstance(named, str) or not named.strip():
        return None
    named = named.strip()
    if len(named) == 15:
        for document_id in linked:
            if document_id[:15] == named:
                return document_id
    return named


class SalesforceDocuments:
    def __init__(self, client: SalesforceClient, *, max_bytes: int | None = None) -> None:
        self.client = client
        self.max_bytes = max_bytes if max_bytes is not None else Limits().max_file_bytes

    def choose(self, contract_id: str) -> FileChoice:
        try:
            return self._choose(contract_id)
        except SalesforceError:
            raise SourceError("source_unavailable") from None

    def _choose(self, contract_id: str) -> FileChoice:
        rows = self.client.query(
            f"SELECT Id, {DOCUMENT_FIELD} FROM Contract "
            f"WHERE Gawe_Contract_Id__c = {soql_literal(contract_id)} LIMIT 2"
        )
        if not rows:
            raise SourceError("source_not_found")
        if len(rows) > 1:  # the external id is unique in the shipped metadata: an org problem
            raise SourceError("source_unavailable")
        record_id = str(rows[0]["Id"])
        links = self.client.query(
            "SELECT ContentDocumentId FROM ContentDocumentLink "
            f"WHERE LinkedEntityId = {soql_literal(record_id)}"
        )
        linked = {str(r["ContentDocumentId"]) for r in links}
        document_id = choose_document(
            _resolve_named(rows[0].get(DOCUMENT_FIELD), linked), linked, require_named=True
        )
        versions = self.client.query(
            "SELECT Id, ContentDocumentId, ContentSize, FileType, Checksum FROM ContentVersion "
            f"WHERE ContentDocumentId = {soql_literal(document_id)} AND IsLatest = true"
        )
        if len(versions) != 1 or not _ID.match(str(versions[0].get("Id", ""))):
            raise SourceError("source_unavailable")  # linked, but its version isn't readable
        v = versions[0]
        size = v.get("ContentSize")
        return FileChoice(
            document_id=document_id,
            version_id=str(v["Id"]),
            label=str(v.get("FileType") or ""),
            size=int(size) if isinstance(size, (int, float)) else None,
            md5=str(v["Checksum"]).lower() if v.get("Checksum") else None,
        )

    def download(self, choice: FileChoice) -> bytes:
        if not _ID.match(choice.version_id):
            raise SourceError("source_unavailable")
        if choice.size is not None and choice.size > self.max_bytes:
            raise SourceError("document_too_large")  # not downloaded at all
        path = (
            f"/services/data/{self.client.config.api_version}/sobjects/ContentVersion/"
            f"{choice.version_id}/VersionData"
        )
        try:
            data = self.client.download(path, max_bytes=self.max_bytes)
        except SalesforceError:
            raise SourceError("source_unavailable") from None
        if data is None:
            raise SourceError("document_too_large")  # the reported size was wrong
        if choice.md5 is not None and hashlib.md5(data).hexdigest() != choice.md5:  # noqa: S324
            raise SourceError("source_unavailable")  # not the bytes the org recorded
        return data
