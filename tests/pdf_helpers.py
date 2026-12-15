"""Test helper: write text lines to a PDF, the way a statement's text layer holds them."""

import io
from collections.abc import Sequence

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

FONT = "Helvetica"
FONT_SIZE = 9
LEADING = 12
MARGIN = 40


def pdf_of(lines: Sequence[str], per_page: int = 40) -> bytes:
    """A PDF with `per_page` lines on each page, one text object per line."""
    buffer = io.BytesIO()
    page = canvas.Canvas(buffer, pagesize=A4)
    height = A4[1]
    for start in range(0, len(lines), per_page):
        page.setFont(FONT, FONT_SIZE)
        for offset, line in enumerate(lines[start : start + per_page]):
            page.drawString(MARGIN, height - MARGIN - offset * LEADING, line)
        page.showPage()
    page.save()
    return buffer.getvalue()
