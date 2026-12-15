"""ICS credit card statements: PDF text extraction and parsing into checked rows.

`extract_lines` turns a statement PDF into text lines; `parse_statement` turns those
lines into a `Statement` whose rows feed `import_parsed`."""

import re

import pypdfium2 as pdfium

_NEWLINE = re.compile(r"\r\n|\r|\n")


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
