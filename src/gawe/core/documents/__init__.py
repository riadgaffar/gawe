"""Turning a contract file into text for the Reader (M37 D5, D6).

A file comes from a system of record as bytes plus the type that system gives it. GAWE checks the
type against the bytes, then extracts the text in a child process with hard limits. Anything over
a limit, or anything the rules can't vouch for, is refused with a fixed code; the text is never cut
short, because a cut-off contract could lose its liability clause.

The child is resource isolation, not a security boundary (D5). It gets the bytes on standard input,
an empty environment, no inherited open files and an empty working folder. On Linux it also gets
memory and CPU limits. It still runs as GAWE's own user, so it could open what GAWE can and reach
the network if a parser bug let a file run code. Real isolation is a deployment choice.

What comes back is the text plus marks: counts and flags, never words from the file.
"""

import json
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

# Every code a refusal may carry. Errors reach callers as these words only (T11).
CODES = frozenset(
    {
        "document_too_large",  # the file, its unpacked parts or its pages are over a limit
        "document_too_long",  # the extracted text is over the character limit
        "document_type_mismatch",  # the bytes aren't the type the source says, or not supported
        "document_encrypted",
        "document_has_no_text",
        "document_has_images",  # images cover too much of a page (D6)
        "document_text_too_sparse",  # too little text for the pages it has (D6)
        "document_timeout",
        "document_unreadable",  # malformed, hostile, or the child died
        "extraction_busy",
    }
)

# The types GAWE reads, and the labels a source may give for each.
TYPE_LABELS: Mapping[str, frozenset[str]] = {
    "pdf": frozenset({"pdf", "application/pdf"}),
    "docx": frozenset(
        {
            "docx",
            "word_x",  # Salesforce's FileType for .docx
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }
    ),
    "text": frozenset({"txt", "text", "md", "markdown", "text/plain", "text/markdown"}),
}


class DocumentError(Exception):
    """A file GAWE won't read, with one of `CODES`."""

    def __init__(self, code: str) -> None:
        if code not in CODES:
            code = "document_unreadable"
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Limits:
    max_file_bytes: int = 10 * 1024 * 1024
    max_unpacked_bytes: int = 50 * 1024 * 1024  # a .docx, all parts together
    max_parts: int = 2_000  # a .docx's zip entries
    max_pages: int = 500  # a PDF
    max_chars: int = 200_000  # the same cap as an upload
    timeout_seconds: float = 30.0  # wall clock; the parent kills the child after it
    memory_bytes: int = 512 * 1024 * 1024  # Linux only: the child's address space
    cpu_seconds: int = 30  # Linux only
    # D6, first guesses; tuned on real files, each change recorded in the plan.
    max_image_share: float = 0.25  # images on a page (or one Word group) over this refuse
    min_chars_per_page: int = 500  # a PDF averaging fewer refuses


@dataclass(frozen=True)
class Marks:
    """What a person should know about the file. Counts and flags only."""

    pages: int | None = None  # PDF only; Word has no pages until it's laid out
    hidden_chars: int = 0  # text a person wouldn't see; kept for the Reader
    hidden_exact: bool = True  # Word counts exactly; a PDF's count is approximate
    tracked_changes: bool = False  # Word only: unresolved, read as accepted


@dataclass(frozen=True)
class Extracted:
    text: str
    kind: str
    marks: Marks = field(default_factory=Marks)


def detect_type(data: bytes) -> str:
    """The type from the file's leading bytes: pdf, docx, text; or `document_type_mismatch`."""
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        return "docx"  # confirmed when unpacked: it must hold word/document.xml
    if b"\x00" in data:
        raise DocumentError("document_type_mismatch")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise DocumentError("document_type_mismatch") from None
    return "text"


def check_type(data: bytes, label: str) -> str:
    """The detected type, if the source's label agrees with it."""
    kind = detect_type(data)
    if label.strip().lower() not in TYPE_LABELS[kind]:
        raise DocumentError("document_type_mismatch")
    return kind


def limits_enforced() -> bool:
    """Whether the child's memory and CPU limits hold on this platform (Linux only)."""
    return sys.platform.startswith("linux")


CHILD = (sys.executable, "-I", "-m", "gawe.core.documents._child")


class Extractor:
    """Extracts in a child process, at most `max_concurrent` at a time in this process.

    `command` is the child to run; tests replace it to check what the child is given."""

    def __init__(
        self,
        limits: Limits = Limits(),  # noqa: B008 - frozen
        *,
        max_concurrent: int = 2,
        command: Sequence[str] = CHILD,
    ) -> None:
        self.limits = limits
        self.command = tuple(command)
        self._slots = threading.BoundedSemaphore(max_concurrent)

    def extract(self, data: bytes, label: str) -> Extracted:
        if len(data) > self.limits.max_file_bytes:
            raise DocumentError("document_too_large")
        kind = check_type(data, label)
        if not self._slots.acquire(blocking=False):
            raise DocumentError("extraction_busy")  # refused at once, never queued
        try:
            return self._run(kind, data)
        finally:
            self._slots.release()

    def _run(self, kind: str, data: bytes) -> Extracted:
        with tempfile.TemporaryDirectory(prefix="gawe-extract-") as folder:
            try:
                done = subprocess.run(
                    [*self.command, kind, json.dumps(asdict(self.limits))],
                    input=data,
                    capture_output=True,
                    env={},
                    cwd=folder,
                    close_fds=True,
                    timeout=self.limits.timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise DocumentError("document_timeout") from None
            except OSError:
                raise DocumentError("document_unreadable") from None
        if done.returncode != 0:
            raise DocumentError("document_unreadable")  # including a child the limits killed
        return _result(done.stdout, kind, self.limits)


def _result(stdout: bytes, kind: str, limits: Limits) -> Extracted:
    """The child's answer, trusted no further than its shape."""
    try:
        reply = json.loads(stdout)
    except ValueError:
        raise DocumentError("document_unreadable") from None
    if not isinstance(reply, dict):
        raise DocumentError("document_unreadable")
    if reply.get("ok") is not True:
        raise DocumentError(str(reply.get("code")))
    text, marks = reply.get("text"), reply.get("marks")
    if not isinstance(text, str) or not isinstance(marks, dict):
        raise DocumentError("document_unreadable")
    if len(text) > limits.max_chars:
        raise DocumentError("document_too_long")
    try:
        return Extracted(text=text, kind=kind, marks=_marks(marks))
    except (TypeError, ValueError):
        raise DocumentError("document_unreadable") from None


def _marks(raw: Mapping[str, Any]) -> Marks:
    pages, hidden = raw.get("pages"), raw.get("hidden_chars")
    exact, tracked = raw.get("hidden_exact"), raw.get("tracked_changes")
    if not (pages is None or (type(pages) is int and pages >= 0)):
        raise ValueError("pages")
    if type(hidden) is not int or hidden < 0:
        raise ValueError("hidden_chars")
    if type(exact) is not bool or type(tracked) is not bool:
        raise ValueError("flags")
    return Marks(pages=pages, hidden_chars=hidden, hidden_exact=exact, tracked_changes=tracked)


def extract_in_process(kind: str, data: bytes, limits: Limits = Limits()) -> Extracted:  # noqa: B008
    """The extraction itself, with no child: what the child runs. Tests call it directly."""
    from gawe.core.documents import _docx, _pdf, _text

    if len(data) > limits.max_file_bytes:
        raise DocumentError("document_too_large")
    readers = {"pdf": _pdf.extract, "docx": _docx.extract, "text": _text.extract}
    text, marks = readers[kind](data, limits)
    if not text.strip():
        raise DocumentError("document_has_no_text")
    if len(text) > limits.max_chars:
        raise DocumentError("document_too_long")
    return Extracted(text=text, kind=kind, marks=marks)


__all__ = [
    "CODES",
    "DocumentError",
    "Extracted",
    "Extractor",
    "Limits",
    "Marks",
    "check_type",
    "detect_type",
    "extract_in_process",
    "limits_enforced",
]
