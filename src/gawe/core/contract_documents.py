"""Document selection shared by a source fetch and trusted preparation (M37 D4).

Choosing a contract's file and downloading it are separate. Preparation only needs to know which
file and version the contract points at now, to compare with the run's reference (D3), so it
calls `choose`, which reads ids and metadata and never the bytes. Only the fetch at the start of a
run downloads, by the exact version `choose` returned: a version is immutable, so a newer upload
in between can't change what the run reads.
"""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Protocol

from gawe.core.sources import SourceError


def choose_document(
    named: str | None, linked: Collection[str], *, require_named: bool = False
) -> str:
    """D4: the named file, which must be linked; else, unless a name is required, the only
    linked file. "Linked" means linked as the caller can see: a system that may hide links
    from GAWE (Salesforce sharing) requires the name, so a hidden second file can't make a
    visible one look like the only one."""
    if not named and require_named:
        raise SourceError("document_not_named" if linked else "document_not_found")
    if named:
        if named not in linked:
            raise SourceError("document_not_linked")
        return named
    if not linked:
        raise SourceError("document_not_found")
    if len(linked) != 1:
        raise SourceError("document_ambiguous")
    return next(iter(linked))


@dataclass(frozen=True)
class FileChoice:
    """The file a contract points at now: ids and what the system says about it, no bytes."""

    document_id: str
    version_id: str
    label: str  # the system's type label (`pdf`, `word_x`, `txt`), checked against the bytes
    size: int | None = None  # as the system reports it; never trusted as a limit on its own
    md5: str | None = None  # the system's checksum, when it keeps one; checked after download


@dataclass(frozen=True)
class FileVersion:
    document_id: str
    version_id: str
    data: bytes
    label: str


class ContractDocuments(Protocol):
    def choose(self, contract_id: str) -> FileChoice:
        """The contract's file (D4), or SourceError with its code. Reads no file content."""
        ...

    def download(self, choice: FileChoice) -> bytes:
        """That exact version's bytes, or SourceError (`document_too_large`, an outage)."""
        ...


def select(documents: ContractDocuments, contract_id: str) -> FileVersion:
    """Choose, then download the chosen version."""
    choice = documents.choose(contract_id)
    return FileVersion(
        choice.document_id, choice.version_id, documents.download(choice), choice.label
    )
