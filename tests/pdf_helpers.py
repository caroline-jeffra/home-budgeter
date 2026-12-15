"""Test helper: write text lines to a PDF, the way a statement's text layer holds them."""

import io
from collections.abc import Sequence

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.ics_synth import FOOTER

FONT = "Helvetica"
FONT_SIZE = 9
LEADING = 12
MARGIN = 40


def _pages(lines: Sequence[str], per_page: int, page_end: str | None) -> list[Sequence[str]]:
    if page_end is None:
        return [lines[start : start + per_page] for start in range(0, len(lines), per_page)]
    pages: list[list[str]] = [[]]
    for line in lines:
        pages[-1].append(line)
        if " ".join(line.split()) == page_end:
            pages.append([])
    return [page for page in pages if page]


def pdf_of(lines: Sequence[str], per_page: int = 40, page_end: str | None = None) -> bytes:
    """A PDF with one text object per line.

    Pages hold `per_page` lines each, or, given `page_end`, end after each line whose words
    equal it, which is how a statement's pages end."""
    buffer = io.BytesIO()
    page = canvas.Canvas(buffer, pagesize=A4)
    height = A4[1]
    for chunk in _pages(lines, per_page, page_end):
        page.setFont(FONT, FONT_SIZE)
        for offset, line in enumerate(chunk):
            page.drawString(MARGIN, height - MARGIN - offset * LEADING, line)
        page.showPage()
    page.save()
    return buffer.getvalue()


def statement_pdf(lines: Sequence[str]) -> bytes:
    """A PDF of rendered statement lines, paginated where the statement's pages end."""
    return pdf_of(lines, page_end=FOOTER[-1])
