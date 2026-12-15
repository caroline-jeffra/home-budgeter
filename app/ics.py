"""ICS credit card statements: PDF text extraction and parsing into checked rows.

`extract_lines` turns a statement PDF into text lines; `parse_statement` turns those
lines into a `Statement` whose rows feed `import_parsed`."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

import pypdfium2 as pdfium

from app.ingest import ParsedRow

_NEWLINE = re.compile(r"\r\n|\r|\n")
_ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")

_EUROS = r"\d{1,3}(?:\.\d{3})*,\d{2}"
_MONTH = r"(?i:jan|feb|maa|mrt|apr|mei|jun|jul|aug|sep|okt|nov|dec)"
_MONTH_NUMBERS = {
    name: number
    for number, names in enumerate(
        (
            ("jan",),
            ("feb",),
            ("maa", "mrt"),
            ("apr",),
            ("mei",),
            ("jun",),
            ("jul",),
            ("aug",),
            ("sep",),
            ("okt",),
            ("nov",),
            ("dec",),
        ),
        start=1,
    )
    for name in names
}
_VALUE = rf"(?:\u20ac ?)?{_EUROS}(?: (?:Af|Bij))?"
_DATES = (
    rf"(?P<day1>\d{{1,2}}) (?P<month1>{_MONTH})[a-z]*\.? "
    rf"(?P<day2>\d{{1,2}}) (?P<month2>{_MONTH})[a-z]*\.? "
)
_HEADER_LABEL = re.compile(r"Datum\b.*\bVolgnummer\b")
_HEADER_VALUE = re.compile(
    rf"(?P<day>\d{{1,2}}) (?P<month>{_MONTH})[a-z]* (?P<year>\d{{4}}) \d+ "
    r"(?P<volgnummer>\d+) \d+ van \d+"
)
_SUMMARY_LABEL = re.compile(r"Totaal ontvangen betalingen.*Totaal nieuwe uitgaven")
_SUMMARY_ROW = re.compile(rf"{_VALUE}(?: {_VALUE}){{3}}")
_SUMMARY_VALUE = re.compile(rf"(?:\u20ac ?)?(?P<euros>{_EUROS})(?: (?P<side>Af|Bij))?")
_SIDED_VALUE = re.compile(rf"{_EUROS} (?:Af|Bij)")
_CARD = re.compile(r"Uw Card met als laatste vier cijfers (?P<last4>\d{4})")
_RATE = re.compile(r"Wisselkoers (?P<currency>[A-Z]{3}) (?P<rate>\d+,\d+)")
_FOREIGN_ROW = re.compile(
    rf"{_DATES}(?P<description>.+?) (?P<foreign>{_EUROS}) (?P<currency>[A-Z]{{3}}) "
    rf"(?P<euros>{_EUROS}) (?P<side>Af)"
)
_PLAIN_ROW = re.compile(rf"{_DATES}(?P<description>.+?) (?P<euros>{_EUROS}) (?P<side>Af|Bij)")
_CARRIED = re.compile(r"\bVORIG SALDO\b", re.IGNORECASE)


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


def _normalize(line: str) -> str:
    """Drop zero-width characters and make every whitespace run one space."""
    return " ".join(_ZERO_WIDTH.sub("", line).split())


def _cents(euros: str) -> int:
    """Cents from Dutch euros like '1.234,56', by string, never float."""
    return int(euros.replace(".", "").replace(",", ""))


def _resolve_date(day: int, month: int, statement_date: date) -> date:
    """A row's date has no year: it is the statement's year, or the one before for a later
    month, so December rows on a January statement roll back."""
    year = statement_date.year - (1 if month > statement_date.month else 0)
    return date(year, month, day)


def _summary_values(line: str) -> tuple[int, int, int, int] | None:
    """The four amounts of a summary amount row, balances signed, or None if it is not one."""
    if not _SUMMARY_ROW.fullmatch(line):
        return None
    amounts: list[int] = []
    sides: list[str | None] = []
    for found in _SUMMARY_VALUE.finditer(line):
        cents = _cents(found["euros"])
        if found["side"] is None and cents != 0:
            return None
        amounts.append(cents)
        sides.append(found["side"])
    previous, payments, spending, new = amounts
    return (
        previous if sides[0] != "Af" else -previous,
        payments,
        spending,
        new if sides[3] != "Af" else -new,
    )


def _month(name: str) -> int:
    return _MONTH_NUMBERS[name[:3].lower()]


def parse_statement(lines: Sequence[str]) -> Statement:
    """Parse the text lines of one ICS statement into its totals and rows."""
    text = [_normalize(line) for line in lines]
    header = _find_header(text)
    statement_date = header[0]
    summary = _find_summary(text)

    rows: list[ParsedRow] = []
    cards: list[str] = []
    carried = 0
    card: str | None = None
    for index, line in enumerate(text):
        line_no = index + 1
        if not line or _SUMMARY_ROW.fullmatch(line) or len(_SIDED_VALUE.findall(line)) >= 2:
            continue
        if found := _CARD.fullmatch(line):
            card = found["last4"]
            cards.append(card)
            continue
        if _RATE.fullmatch(line):
            continue
        row = _FOREIGN_ROW.fullmatch(line) or _PLAIN_ROW.fullmatch(line)
        if row is None:
            continue
        amount = _cents(row["euros"]) * (-1 if row["side"] == "Af" else 1)
        if _CARRIED.search(row["description"]):
            carried += amount
            continue
        rows.append(
            ParsedRow(
                booked_on=_resolve_date(int(row["day2"]), _month(row["month2"]), statement_date),
                amount_cents=amount,
                balance_after_cents=None,
                description=row["description"],
                raw_description=row["description"],
                balance_before_cents=None,
                line_no=line_no,
                transacted_on=_resolve_date(
                    int(row["day1"]), _month(row["month1"]), statement_date
                ),
                card_identifier=card,
            )
        )
    previous, payments, spending, new = summary
    return Statement(
        statement_date=statement_date,
        volgnummer=header[1],
        cards=tuple(cards),
        previous_balance_cents=previous,
        payments_cents=payments,
        spending_cents=spending,
        new_balance_cents=new,
        carried_cents=carried,
        rows=tuple(rows),
    )


def _find_header(text: list[str]) -> tuple[date, int]:
    for index, line in enumerate(text[:-1]):
        if _HEADER_LABEL.search(line) and (found := _HEADER_VALUE.fullmatch(text[index + 1])):
            parsed = date(int(found["year"]), _month(found["month"]), int(found["day"]))
            return parsed, int(found["volgnummer"])
    raise ValueError("no statement header")


def _find_summary(text: list[str]) -> tuple[int, int, int, int]:
    for index, line in enumerate(text[:-1]):
        if _SUMMARY_LABEL.search(line) and (found := _summary_values(text[index + 1])):
            return found
    raise ValueError("no summary box")
