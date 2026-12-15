"""Tests for `extract_lines`: statement PDFs to text lines."""

import re

from app.ics import extract_lines
from tests.pdf_helpers import pdf_of

LINES = [
    "Datum Volgnummer",
    "15 maart 2026 12345678901 3 1 van 1",
    "€ 1.234,56 Af € 0,00 € 12,00 Bij",
    "12 mrt. 13 mrt. Café de Jaren Amsterdam 4,50 Af",
    "12 mrt. 13 mrt. NBSP between words 1,00 Bij",
    "Wisselkoers USD 1,0825",
]


def _spaced(lines: list[str]) -> list[str]:
    """Lines with every whitespace run as one space: pdfium may emit an NBSP as a plain space."""
    return [re.sub(r"\s+", " ", line) for line in lines]


def test_a_written_pdf_extracts_to_its_lines() -> None:
    assert _spaced(extract_lines(pdf_of(LINES))) == _spaced(LINES)


def test_euro_sign_and_non_ascii_text_survive_exactly() -> None:
    extracted = extract_lines(pdf_of(LINES))
    assert extracted[2] == LINES[2]
    assert extracted[3] == LINES[3]


def test_lines_on_later_pages_follow_in_order() -> None:
    assert _spaced(extract_lines(pdf_of(LINES, per_page=2))) == _spaced(LINES)
