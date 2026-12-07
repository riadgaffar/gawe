"""Where a run's document comes from, when its profile names a source.

A profile with a source (IT access reads tickets; contract review, since M37, can read the
contract's own file) takes a `source_id` from the caller instead of an uploaded document. The
server fetches the text itself, so the text the Reader reads and the record policy trusts are the
same record. Fetching fails closed with a code, before any planning.

Since M37 a fetch also says which document version it read (`DocumentRef`): the system, the
document and version ids, the SHA-256 of the bytes and what extraction found (counts and flags,
never text). The run keeps it, so a reviewer can see what a rating was based on, and preparation
can check the document hasn't changed since (D3).
"""

import hashlib
from dataclasses import dataclass
from typing import Protocol

from pydantic import Field

from gawe.core.documents import CODES as EXTRACTION_CODES
from gawe.core.documents import DocumentError, Extractor
from gawe.core.models import FrozenModel


class SourceError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# M37 D10: refusals that are about the document itself, so they count in coverage. Anything
# else a source can say is operational and never counted: no such record (`source_not_found`),
# a system that fails or can't be reached (`source_unavailable`, and `source_unreadable` from the
# ticket system, which only ever means its database failed), or busy.
COVERAGE_CODES = (EXTRACTION_CODES - {"extraction_busy"}) | {
    "document_not_found",  # the record has no document
    "document_ambiguous",  # several documents and none chosen
    "document_not_linked",  # the chosen document isn't the record's
    "document_not_named",  # files are linked but none is named, where a name is required
}
BUSY = "extraction_busy"
# A system that can't be reached or is failing: not the document's fault, never in coverage.
OUTAGE = "source_unavailable"


class DocumentRef(FrozenModel):
    """Which document version a run read. Ids, a hash, sizes and marks; never text."""

    system: str = Field(min_length=1, max_length=40)
    document_id: str = Field(min_length=1, max_length=100)
    version_id: str = Field(min_length=1, max_length=100)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    byte_size: int = Field(ge=0)
    file_type: str = Field(min_length=1, max_length=20)
    # What extraction found (M37 D6): counts and flags only.
    pages: int | None = Field(default=None, ge=0)
    hidden_chars: int = Field(default=0, ge=0)
    hidden_exact: bool = True
    tracked_changes: bool = False


@dataclass(frozen=True)
class Document:
    text: str
    ref: DocumentRef


class DocumentSource(Protocol):
    def fetch(self, tenant_id: str, source_id: str) -> Document:
        """The record's document and which version it is, or SourceError with a code
        (`source_not_found`, a coverage code, `extraction_busy`, `source_unavailable`, ...)."""
        ...


def text_document(system: str, document_id: str, version_id: str, text: str) -> Document:
    """A record whose document is already text (a ticket's body)."""
    data = text.encode("utf-8")
    return Document(
        text=text,
        ref=DocumentRef(
            system=system,
            document_id=document_id,
            version_id=version_id,
            sha256=hashlib.sha256(data).hexdigest(),
            byte_size=len(data),
            file_type="text",
        ),
    )


def file_document(
    extractor: Extractor,
    *,
    system: str,
    document_id: str,
    version_id: str,
    data: bytes,
    label: str,
) -> Document:
    """A file from a system of record, turned into text under the extraction limits (D5)."""
    try:
        extracted = extractor.extract(data, label)
    except DocumentError as exc:
        raise SourceError(exc.code) from None
    marks = extracted.marks
    return Document(
        text=extracted.text,
        ref=DocumentRef(
            system=system,
            document_id=document_id,
            version_id=version_id,
            sha256=hashlib.sha256(data).hexdigest(),
            byte_size=len(data),
            file_type=extracted.kind,
            pages=marks.pages,
            hidden_chars=marks.hidden_chars,
            hidden_exact=marks.hidden_exact,
            tracked_changes=marks.tracked_changes,
        ),
    )
