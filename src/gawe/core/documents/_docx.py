"""Word (.docx): the body's text read as if tracked changes were accepted, plus images (D6).

- The zip is checked from its directory before anything is unpacked (parts, total size), and
  again while unpacking, since the directory can lie.
- XML is parsed with `defusedxml`, with document type declarations forbidden, so entity bombs
  and external entities are refused.
- Text: the body, footnotes and endnotes, then headers and footers. Comments are left out.
  Insertions are in and deletions out; any tracked change sets a mark.
- Hidden text (hidden runs, white text, text under one point, directly or through a style) is
  kept for the Reader and counted.
- Images in the body are grouped: those in one paragraph, or in consecutive paragraphs with no
  text between them, form one group. A group drawn larger than a quarter of its section's page
  refuses the file. Headers and footers aren't checked: a logo lives there.
"""

import io
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from xml.etree.ElementTree import Element

from defusedxml import ElementTree as SafeTree

from gawe.core.documents import DocumentError, Limits, Marks

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
V = "{urn:schemas-microsoft-com:vml}"

BODY_PARTS = ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml")
EDGE_PART = re.compile(r"word/(header|footer)\d*\.xml")
EMU_PER_TWIP = 635
EMU_PER_POINT = 12_700
LETTER_TWIPS = (12_240, 15_840)  # when a section names no page size
TRACKED = {f"{W}{t}" for t in ("ins", "del", "moveFrom", "moveTo", "rPrChange", "pPrChange")}
SKIPPED = {f"{W}{t}" for t in ("del", "moveFrom")}  # read as accepted: their text is gone
OFF = {"0", "false", "off"}
CHUNK = 64 * 1024


def extract(data: bytes, limits: Limits) -> tuple[str, Marks]:
    try:
        return _extract(data, limits)
    except DocumentError:
        raise
    except Exception:  # noqa: BLE001 - malformed or hostile: refuse, never guess
        raise DocumentError("document_unreadable") from None


def _parts(data: bytes, limits: Limits) -> dict[str, bytes]:
    archive = zipfile.ZipFile(io.BytesIO(data))
    infos = archive.infolist()
    if len(infos) > limits.max_parts:
        raise DocumentError("document_too_large")
    if sum(i.file_size for i in infos) > limits.max_unpacked_bytes:
        raise DocumentError("document_too_large")
    names = {i.filename for i in infos}
    if "word/document.xml" not in names:
        raise DocumentError("document_type_mismatch")  # a zip, but not a Word document
    wanted = [
        i
        for i in infos
        if i.filename in BODY_PARTS
        or i.filename == "word/styles.xml"
        or EDGE_PART.fullmatch(i.filename)
    ]
    read, total = {}, 0
    for info in wanted:
        chunks = []
        with archive.open(info) as part:
            while chunk := part.read(CHUNK):
                total += len(chunk)
                if total > limits.max_unpacked_bytes:
                    raise DocumentError("document_too_large")
                chunks.append(chunk)
        read[info.filename] = b"".join(chunks)
    return read


def _xml(raw: bytes) -> Element:
    return SafeTree.fromstring(raw, forbid_dtd=True, forbid_entities=True, forbid_external=True)


def _on(element: Element | None) -> bool:
    if element is None:
        return False
    return element.get(f"{W}val", "true").lower() not in OFF


def _hides(rpr: Element | None) -> bool | None:
    """Whether run properties hide text: True, False, or None when they don't say."""
    if rpr is None:
        return None
    vanish = rpr.find(f"{W}vanish")
    if vanish is not None:
        return _on(vanish)
    color = rpr.find(f"{W}color")
    if color is not None and color.get(f"{W}val", "").upper() == "FFFFFF":
        return True
    size = rpr.find(f"{W}sz")
    if size is not None:
        try:
            return int(size.get(f"{W}val", "24")) < 2  # half-points: under one point
        except ValueError:
            return None
    return None


class _Styles:
    """Which styles hide their text, following `basedOn` a few steps."""

    def __init__(self, root: Element | None) -> None:
        self.hides: dict[str, bool | None] = {}
        self.based: dict[str, str] = {}
        if root is None:
            return
        for style in root.iter(f"{W}style"):
            sid = style.get(f"{W}styleId")
            if not sid:
                continue
            self.hides[sid] = _hides(style.find(f"{W}rPr"))
            based = style.find(f"{W}basedOn")
            if based is not None and based.get(f"{W}val"):
                self.based[sid] = based.get(f"{W}val", "")

    def hidden(self, sid: str | None) -> bool:
        for _ in range(10):
            if not sid:
                return False
            if self.hides.get(sid) is not None:
                return bool(self.hides[sid])
            sid = self.based.get(sid)
        return False


@dataclass
class _Paragraph:
    text: str
    image_area: float  # EMU²
    page_area: float  # EMU² of its section's page


def _length(value: str) -> float:
    """A VML length in points (pt, in, cm, mm, px); unknown units refuse."""
    match = re.fullmatch(r"\s*([0-9.]+)\s*(pt|in|cm|mm|px)?\s*", value)
    if match is None:
        raise DocumentError("document_has_images")
    number, unit = float(match.group(1)), match.group(2) or "px"
    return number * {"pt": 1, "in": 72, "cm": 72 / 2.54, "mm": 72 / 25.4, "px": 0.75}[unit]


def _images(paragraph: Element) -> float:
    area = 0.0
    for extent in paragraph.iter(f"{WP}extent"):
        area += float(extent.get("cx", "0")) * float(extent.get("cy", "0"))
    for shape in paragraph.iter(f"{V}shape"):
        if shape.find(f"{V}imagedata") is None:
            continue
        style = dict(
            item.split(":", 1) for item in shape.get("style", "").split(";") if ":" in item
        )
        width = _length(style.get("width", "")) * EMU_PER_POINT
        height = _length(style.get("height", "")) * EMU_PER_POINT
        area += width * height
    return area


class _Reader:
    def __init__(self, styles: _Styles) -> None:
        self.styles = styles
        self.hidden = 0
        self.tracked = False

    def text(self, element: Element, hidden: bool = False) -> str:
        """The text under `element`, as accepted, counting hidden characters."""
        out: list[str] = []
        self._walk(element, hidden, out)
        return "".join(out)

    def _walk(self, element: Element, hidden: bool, out: list[str]) -> None:
        tag = element.tag
        if tag in TRACKED:
            self.tracked = True
        if tag in SKIPPED:
            return
        if tag == f"{W}p":
            ppr = element.find(f"{W}pPr")
            style = ppr.find(f"{W}pStyle") if ppr is not None else None
            if style is not None and self.styles.hidden(style.get(f"{W}val")):
                hidden = True
        if tag == f"{W}r":
            rpr = element.find(f"{W}rPr")
            direct = _hides(rpr)
            style = rpr.find(f"{W}rStyle") if rpr is not None else None
            if direct is not None:
                hidden = hidden or direct
            elif style is not None and self.styles.hidden(style.get(f"{W}val")):
                hidden = True
        if tag == f"{W}t":
            value = element.text or ""
            if hidden:
                self.hidden += len(value)
            out.append(value)
        elif tag in (f"{W}tab",):
            out.append("\t")
        elif tag in (f"{W}br", f"{W}cr"):
            out.append("\n")
        for child in element:
            self._walk(child, hidden, out)
        if tag == f"{W}p":
            out.append("\n")


def _page_area(sect: Element | None) -> float:
    width, height = LETTER_TWIPS
    size = sect.find(f"{W}pgSz") if sect is not None else None
    if size is not None:
        width = int(size.get(f"{W}w", width))
        height = int(size.get(f"{W}h", height))
    if width <= 0 or height <= 0:
        raise DocumentError("document_unreadable")
    return float(width * EMU_PER_TWIP) * float(height * EMU_PER_TWIP)


def _body_paragraphs(body: Element, reader: _Reader) -> Iterator[_Paragraph]:
    """Paragraphs not inside another paragraph (a text box's), with their section's page."""
    parents = {child: parent for parent in body.iter() for child in parent}

    def nested(p: Element) -> bool:
        node = parents.get(p)
        while node is not None:
            if node.tag == f"{W}p":
                return True
            node = parents.get(node)
        return False

    outer = [p for p in body.iter(f"{W}p") if not nested(p)]
    # A paragraph's sectPr ends its section; the body's own sectPr is the last section's.
    pages: list[float] = []
    pending = 0
    for p in outer:
        pending += 1
        ppr = p.find(f"{W}pPr")
        sect = ppr.find(f"{W}sectPr") if ppr is not None else None
        if sect is not None:
            pages += [_page_area(sect)] * pending
            pending = 0
    pages += [_page_area(body.find(f"{W}sectPr"))] * pending
    for p, page in zip(outer, pages, strict=True):
        scratch = _Reader(reader.styles)  # text for grouping only; counted once, below
        yield _Paragraph(text=scratch.text(p), image_area=_images(p), page_area=page)


def _check_images(body: Element, reader: _Reader, limits: Limits) -> None:
    group, page = 0.0, 0.0
    for paragraph in _body_paragraphs(body, reader):
        group += paragraph.image_area
        page = paragraph.page_area
        if group > limits.max_image_share * page:
            raise DocumentError("document_has_images")
        if paragraph.text.strip():
            group = 0.0


def _extract(data: bytes, limits: Limits) -> tuple[str, Marks]:
    parts = _parts(data, limits)
    styles = _Styles(_xml(parts["word/styles.xml"]) if "word/styles.xml" in parts else None)
    reader = _Reader(styles)
    document = _xml(parts["word/document.xml"])
    body = document.find(f"{W}body")
    if body is None:
        raise DocumentError("document_unreadable")
    _check_images(body, reader, limits)
    texts = [reader.text(body)]
    for name in BODY_PARTS[1:]:
        if name in parts:
            texts.append(reader.text(_xml(parts[name])))
    for name in sorted(n for n in parts if EDGE_PART.fullmatch(n)):
        texts.append(reader.text(_xml(parts[name])))
    text = "\n".join(t for t in texts if t.strip())
    return text, Marks(
        hidden_chars=reader.hidden, hidden_exact=True, tracked_changes=reader.tracked
    )
