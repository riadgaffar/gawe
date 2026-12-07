"""PDF and Word test files, generated (M37 D7): no binaries in the repo.

PDFs are written by hand, object by object, so a test controls exactly what each page's content
stream draws: text with the standard Helvetica font, and 1x1 images scaled into place with `cm`.
Word files are zips of hand-written XML.
"""

import io
import zipfile
from collections.abc import Iterable, Sequence

PAGE = (612.0, 792.0)  # US Letter in points

CLAUSE = (
    "The Supplier shall provide the Services described in the Statement of Work with reasonable "
    "skill and care. Each party's total liability under this Agreement is capped at the fees paid "
    "in the twelve months before the claim. Either party may terminate for material breach not "
    "remedied within thirty days of written notice. "
)


def contract_text(chars: int) -> str:
    """Contract-like text of at least `chars` characters."""
    out = ""
    while len(out) < chars:
        out += CLAUSE
    return out


# -- PDF ----------------------------------------------------------------------------------------


def _escape(text: str) -> bytes:
    raw = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return raw.encode("latin-1")


def text_ops(
    text: str, *, x: float = 50, y: float = 740, size: float = 10, prefix: bytes = b""
) -> bytes:
    """Lines of text from (x, y) down; `prefix` goes inside BT (e.g. b"3 Tr", b"1 g")."""
    lines, line = [], ""
    for word in text.split():
        if len(line) + len(word) > 95:
            lines.append(line)
            line = ""
        line += word + " "
    lines.append(line)
    ops = [b"BT", b"/F1 %g Tf" % size, prefix, b"%g %g Td" % (x, y), b"%g TL" % (size * 1.2)]
    for i, chunk in enumerate(lines):
        ops.append(
            (b"(" + _escape(chunk) + b") Tj") if i == 0 else (b"T* (" + _escape(chunk) + b") Tj")
        )
    ops.append(b"ET")
    return b"\n".join(op for op in ops if op)


def image_ops(x: float, y: float, w: float, h: float, name: bytes = b"/Im1") -> bytes:
    return b"q %g 0 0 %g %g %g cm %s Do Q" % (w, h, x, y, name)


def inline_image_ops(x: float, y: float, w: float, h: float) -> bytes:
    return b"q %g 0 0 %g %g %g cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x80 EI Q" % (w, h, x, y)


def vector_ops(count: int) -> bytes:
    """Many small filled rectangles: what text converted to outlines looks like."""
    return b"\n".join(
        b"%g %g 3 4 re f" % (40 + (i % 100) * 5, 60 + (i // 100) * 6) for i in range(count)
    )


def pdf(
    pages: Sequence[bytes],
    *,
    size: tuple[float, float] = PAGE,
    form: bytes | None = None,
    form_matrix: bytes = b"1 0 0 1 0 0",
) -> bytes:
    """A PDF with one page per content stream. Resources: /F1 (Helvetica), /Im1 (a 1x1 gray
    image) and, when `form` is given, /Fm1, a form XObject whose content is `form`, drawn
    through `form_matrix`."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    def stream(header: bytes, data: bytes) -> bytes:
        return b"<< %s /Length %d >>\nstream\n%s\nendstream" % (header, len(data), data)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    image = add(
        stream(
            b"/Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
            b"/BitsPerComponent 8",
            b"\x80",
        )
    )
    xobjects = b"/Im1 %d 0 R" % image
    if form is not None:
        fm = add(
            stream(
                b"/Type /XObject /Subtype /Form /BBox [0 0 1 1] /Matrix [%s] "
                b"/Resources << /XObject << /Im1 %d 0 R >> >>" % (form_matrix, image),
                form,
            )
        )
        xobjects += b" /Fm1 %d 0 R" % fm
    resources = b"<< /Font << /F1 %d 0 R >> /XObject << %s >> >>" % (font, xobjects)
    pages_id = len(objects) + 1 + 2 * len(pages)  # after every page and its content
    kids = []
    for content in pages:
        c = add(stream(b"", content))
        kids.append(
            add(
                b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %g %g] "
                b"/Resources %s /Contents %d 0 R >>" % (pages_id, size[0], size[1], resources, c)
            )
        )
    assert (
        add(
            b"<< /Type /Pages /Kids [%s] /Count %d >>"
            % (b" ".join(b"%d 0 R" % k for k in kids), len(kids))
        )
        == pages_id
    )
    catalog = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)

    out = io.BytesIO()
    out.write(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n%s\nendobj\n" % (number, body))
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(
        b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(objects) + 1, catalog, xref)
    )
    return out.getvalue()


def text_page(chars: int = 1500, *, y: float = 740) -> bytes:
    return text_ops(contract_text(chars), y=y)


def encrypted(data: bytes) -> bytes:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
    writer.encrypt("secret")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# -- Word ---------------------------------------------------------------------------------------

NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
    'xmlns:v="urn:schemas-microsoft-com:vml"'
)
EMU_PER_TWIP = 635
LETTER = (12_240, 15_840)  # twips


def w_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def run(text: str, props: str = "") -> str:
    rpr = f"<w:rPr>{props}</w:rPr>" if props else ""
    return f'<w:r>{rpr}<w:t xml:space="preserve">{w_text(text)}</w:t></w:r>'


def para(*runs: str, ppr: str = "") -> str:
    return f"<w:p>{f'<w:pPr>{ppr}</w:pPr>' if ppr else ''}{''.join(runs)}</w:p>"


def drawing(share: float, page: tuple[int, int] = LETTER) -> str:
    """An inline image covering `share` of the page's area (same aspect as the page)."""
    scale = share**0.5
    cx = int(page[0] * EMU_PER_TWIP * scale)
    cy = int(page[1] * EMU_PER_TWIP * scale)
    return (
        f'<w:r><w:drawing><wp:inline><wp:extent cx="{cx}" cy="{cy}"/></wp:inline></w:drawing></w:r>'
    )


def vml_image(width_pt: float, height_pt: float) -> str:
    return (
        f'<w:r><w:pict><v:shape style="width:{width_pt}pt;height:{height_pt}pt">'
        "<v:imagedata/></v:shape></w:pict></w:r>"
    )


def docx(
    paragraphs: Iterable[str],
    *,
    page: tuple[int, int] = LETTER,
    styles: str | None = None,
    parts: dict[str, bytes] | None = None,
    doctype: str = "",
) -> bytes:
    body = "".join(paragraphs)
    sect = f'<w:sectPr><w:pgSz w:w="{page[0]}" w:h="{page[1]}"/></w:sectPr>'
    document = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>{doctype}'
        f"<w:document {NS}><w:body>{body}{sect}</w:body></w:document>"
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types/>')
        archive.writestr("word/document.xml", document)
        if styles is not None:
            archive.writestr("word/styles.xml", f"<w:styles {NS}>{styles}</w:styles>")
        for name, data in (parts or {}).items():
            archive.writestr(name, data)
    return out.getvalue()


def word_part(body: str) -> bytes:
    """A header, footer, footnotes or comments part holding `body`."""
    return f"<w:hdr {NS}>{body}</w:hdr>".encode()
