"""PDF: the text layer, plus what the content streams say about images and hidden text (D6).

The text comes from pypdf. Separately, each page's content stream is walked with its graphics
state, so that:
- every image drawn (an image XObject, an inline image, or one inside a form XObject) adds the
  area it covers on the page; images covering more than a quarter of any page refuse the file,
  whatever text sits beside them;
- text drawn invisibly (render mode 3), in white, or smaller than one point is counted as hidden.
  The count is of the bytes shown, so it's approximate: a two-byte font counts each glyph twice.

Encrypted files are refused, as is a file with no text, or too little text for its pages.
"""

import io
import math
from collections.abc import Iterator
from typing import Any

from pypdf import PdfReader
from pypdf.generic import ContentStream, DictionaryObject

from gawe.core.documents import DocumentError, Limits, Marks

Matrix = tuple[float, float, float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
MAX_FORM_DEPTH = 8
MAX_OPERATIONS = 2_000_000  # across a whole file; a stream built to loop forever stops here


def multiply(m: Matrix, n: Matrix) -> Matrix:
    """m then n, as PDF composes them (row vectors: m × n)."""
    a, b, c, d, e, f = m
    p, q, r, s, t, u = n
    return (
        a * p + b * r,
        a * q + b * s,
        c * p + d * r,
        c * q + d * s,
        e * p + f * r + t,
        e * q + f * s + u,
    )


def unit_area(m: Matrix) -> float:
    """The area the unit square covers under m: an image is drawn into the unit square."""
    a, b, c, d, _, _ = m
    return abs(a * d - b * c)


def _number(value: Any) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("not finite")
    return number


def _matrix(values: Any) -> Matrix:
    numbers = [_number(v) for v in values]
    if len(numbers) != 6:
        raise ValueError("matrix")
    return (numbers[0], numbers[1], numbers[2], numbers[3], numbers[4], numbers[5])


def _shown_bytes(operand: Any) -> int:
    raw = getattr(operand, "original_bytes", None)
    if isinstance(raw, bytes):
        return len(raw)
    if isinstance(operand, bytes | str):
        return len(operand)
    return 0


class _Walk:
    """One page's content, with nested forms: image area and hidden text."""

    def __init__(self, reader: PdfReader, budget: list[int]) -> None:
        self.reader = reader
        self.budget = budget  # shared across pages: [operations left]
        self.image_area = 0.0
        self.hidden = 0

    def page(self, page: Any) -> None:
        contents = page.get_contents()
        if contents is None:
            return
        resources = page.get("/Resources")
        self._stream(contents, resources, IDENTITY, 0)

    def _operations(self, contents: Any) -> Iterator[tuple[list[Any], bytes]]:
        stream = (
            contents
            if isinstance(contents, ContentStream)
            else ContentStream(contents, self.reader)
        )
        for operands, operator in stream.operations:
            self.budget[0] -= 1
            if self.budget[0] < 0:
                raise DocumentError("document_too_large")
            yield operands, operator

    def _stream(self, contents: Any, resources: Any, ctm: Matrix, depth: int) -> None:
        if depth > MAX_FORM_DEPTH:
            raise DocumentError("document_unreadable")
        resources = resources.get_object() if resources is not None else None
        xobjects = resources.get("/XObject") if isinstance(resources, DictionaryObject) else None
        xobjects = xobjects.get_object() if xobjects is not None else None
        # Graphics state: (ctm, render mode, white fill); text state: font size, text matrix.
        stack: list[tuple[Matrix, int, bool]] = []
        mode, white = 0, False
        size, tm = 0.0, IDENTITY
        for operands, op in self._operations(contents):
            if op == b"q":
                stack.append((ctm, mode, white))
            elif op == b"Q":
                if stack:
                    ctm, mode, white = stack.pop()
            elif op == b"cm":
                ctm = multiply(_matrix(operands), ctm)
            elif op == b"BT":
                tm = IDENTITY
            elif op == b"Tm":
                tm = _matrix(operands)
            elif op == b"Tf" and len(operands) == 2:
                size = abs(_number(operands[1]))
            elif op == b"Tr" and operands:
                mode = int(_number(operands[0]))
            elif op == b"g" and len(operands) == 1:
                white = _number(operands[0]) >= 0.99
            elif op == b"rg" and len(operands) == 3:
                white = all(_number(v) >= 0.99 for v in operands)
            elif op == b"k" and len(operands) == 4:
                white = all(_number(v) <= 0.01 for v in operands)
            elif op in (b"Tj", b"'", b'"', b"TJ"):
                shown = operands[-1] if operands else None
                count = (
                    sum(_shown_bytes(item) for item in shown)
                    if op == b"TJ" and isinstance(shown, list)
                    else _shown_bytes(shown)
                )
                scale = math.sqrt(unit_area(multiply(tm, ctm)))
                if mode in (3, 7) or white or size * scale < 1.0:
                    self.hidden += count
            elif op == b"INLINE IMAGE":
                self.image_area += unit_area(ctm)
            elif op == b"Do" and operands and xobjects is not None:
                target = xobjects.get(operands[0])
                if target is None:
                    continue
                target = target.get_object()
                subtype = target.get("/Subtype")
                if subtype == "/Image":
                    self.image_area += unit_area(ctm)
                elif subtype == "/Form":
                    matrix = target.get("/Matrix")
                    inner = multiply(_matrix(matrix), ctm) if matrix is not None else ctm
                    inner_resources = target.get("/Resources") or resources
                    self._stream(target, inner_resources, inner, depth + 1)


def extract(data: bytes, limits: Limits) -> tuple[str, Marks]:
    try:
        return _extract(data, limits)
    except DocumentError:
        raise
    except Exception:  # noqa: BLE001 - malformed or hostile: refuse, never guess
        raise DocumentError("document_unreadable") from None


def _extract(data: bytes, limits: Limits) -> tuple[str, Marks]:
    reader = PdfReader(io.BytesIO(data), strict=False)
    if reader.is_encrypted:
        raise DocumentError("document_encrypted")
    pages = list(reader.pages)
    if len(pages) > limits.max_pages:
        raise DocumentError("document_too_large")
    budget = [MAX_OPERATIONS]
    texts: list[str] = []
    hidden, crowded = 0, False
    for page in pages:
        text = page.extract_text() or ""
        texts.append(text)
        if sum(len(t) for t in texts) > limits.max_chars:
            raise DocumentError("document_too_long")
        walk = _Walk(reader, budget)
        walk.page(page)
        hidden += walk.hidden
        box = page.cropbox
        page_area = abs(float(box.width) * float(box.height))
        if page_area <= 0 or walk.image_area > limits.max_image_share * page_area:
            crowded = True
    text = "\n\n".join(texts)
    if not text.strip():
        raise DocumentError("document_has_no_text")
    if crowded:
        raise DocumentError("document_has_images")
    if len(text.strip()) < limits.min_chars_per_page * len(pages):
        raise DocumentError("document_text_too_sparse")
    return text, Marks(pages=len(pages), hidden_chars=hidden, hidden_exact=False)
