"""ICS credit card statements: PDF text extraction and parsing into checked rows.

`extract_lines` turns a statement PDF into text lines; `parse_statement` turns those
lines into a `Statement` whose rows feed `import_parsed`."""

import re
from dataclasses import dataclass
from datetime import date

import pypdfium2 as pdfium

from app.ingest import ParsedRow

_NEWLINE = re.compile(r"\r\n|\r|\n")


@dataclass(frozen=True, slots=True)
class Statement:
    """One parsed statement. Balances are signed from the account's view: owed is negative."""

    statement_date: date
    volgnummer: int
    cards: tuple[str, ...]
    """The last four digits of each card section, in statement order."""
    previous_balance_cents: int
    payments_cents: int
    spending_cents: int
    new_balance_cents: int
    carried_cents: int
    """The sum of the `VORIG SALDO` rows, which count toward `payments_cents`."""
    rows: tuple[ParsedRow, ...]


def extract_lines(pdf: bytes) -> list[str]:
    """One entry per non-blank text line of the PDF, in page order, otherwise unchanged."""
    document = pdfium.PdfDocument(pdf)
    try:
        lines: list[str] = []
        for index in range(len(document)):
            page = document[index]
            try:
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_range()
                finally:
                    textpage.close()
            finally:
                page.close()
            lines.extend(line for line in _NEWLINE.split(text) if line.strip())
        return lines
    finally:
        document.close()
