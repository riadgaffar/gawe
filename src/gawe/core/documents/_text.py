"""Plain text and Markdown: UTF-8, read as it is."""

from gawe.core.documents import DocumentError, Limits, Marks


def extract(data: bytes, limits: Limits) -> tuple[str, Marks]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise DocumentError("document_type_mismatch") from None
    if "\x00" in text:
        raise DocumentError("document_type_mismatch")
    return text, Marks()
