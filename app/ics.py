"""ICS credit card statements: PDF text extraction and parsing into checked rows.

`extract_lines` turns a statement PDF into text lines; `parse_statement` turns those
lines into a `Statement` whose rows feed `import_parsed`."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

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
_ENDS_WITH_AMOUNT = re.compile(rf"{_EUROS} (?:Af|Bij)$")
_CARRIED = re.compile(r"\bVORIG SALDO\b", re.IGNORECASE)


class Check(StrEnum):
    """The checks a statement must pass, in the order they are made."""

    HEADER = "header"
    SUMMARY = "summary"
    SUMMARY_REPEAT = "summary_repeat"
    FX_PAIRING = "fx_pairing"
    FX_RATE = "fx_rate"
    UNRECOGNIZED_ROW = "unrecognized_row"
    DATES = "dates"
    SPENDING = "spending"
    PAYMENTS = "payments"
    BALANCE = "balance"
    UNREADABLE = "unreadable"


class StatementFormatError(ValueError):
    """A statement failed a check. It names the check and a line number, never statement text."""

    def __init__(self, check: Check, line_no: int | None = None) -> None:
        super().__init__(check, line_no)
        self.check = check
        self.line_no = line_no

    def __str__(self) -> str:
        where = "" if self.line_no is None else f" at line {self.line_no}"
        return f"{self.check.value}{where}"

    def __repr__(self) -> str:
        return f"StatementFormatError({self.check.value!r}, {self.line_no!r})"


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
    """One entry per non-blank text line of the PDF, in page order, otherwise unchanged.

    Raises `StatementFormatError(Check.UNREADABLE)` for bytes pdfium cannot read, whatever
    pdfium raises: a hostile file can fail in ways `PdfiumError` does not cover."""
    try:
        return _extract_lines(pdf)
    except Exception:
        pass
    # Raised outside the `except`, so the error has no `__context__` holding the original.
    raise StatementFormatError(Check.UNREADABLE)


def _extract_lines(pdf: bytes) -> list[str]:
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


def _resolve_transacted(day: int, month: int, booked_on: date) -> date:
    """A purchase is on or before its booking: the booking's year, or the one before when
    the purchase's month and day come after the booking's."""
    year = booked_on.year - (1 if (month, day) > (booked_on.month, booked_on.day) else 0)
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
    # Payments received come in as `Bij` and new spending goes out as `Af`.
    if sides[1] not in (None, "Bij") or sides[2] not in (None, "Af"):
        return None
    return (
        previous if sides[0] != "Af" else -previous,
        payments,
        spending,
        new if sides[3] != "Af" else -new,
    )


def _month(name: str) -> int:
    return _MONTH_NUMBERS[name[:3].lower()]


@dataclass
class _Cursor:
    """The line being read, so a failure of any kind can say where."""

    line_no: int | None = None


@dataclass
class _Foreign:
    line_no: int
    foreign_cents: int
    euros_cents: int
    currency: str
    rate: Decimal | None = None


def parse_statement(lines: Sequence[str]) -> Statement:
    """Parse the text lines of one ICS statement into its totals and rows.

    Raises only `StatementFormatError`, which carries a check name and a line number."""
    cursor = _Cursor()
    try:
        return _parse(lines, cursor)
    except StatementFormatError:
        raise
    except Exception:
        pass
    # Raised outside the `except`, so the error has no `__context__` holding the original.
    raise StatementFormatError(Check.UNREADABLE, cursor.line_no)


def _parse(lines: Sequence[str], cursor: _Cursor) -> Statement:
    text = [_normalize(line) for line in lines]
    statement_date, volgnummer = _find_header(text)
    previous, payments, spending, new = _find_summary(text)

    rows: list[ParsedRow] = []
    cards: list[str] = []
    foreign_rows: list[_Foreign] = []
    pending: _Foreign | None = None
    pairing_failure: int | None = None
    unrecognized: int | None = None
    carried = 0
    card: str | None = None
    for index, line in enumerate(text):
        line_no = cursor.line_no = index + 1
        if not line:
            continue
        found_rate = _RATE.fullmatch(line)
        if pending is not None and found_rate is None:
            pairing_failure = pairing_failure or pending.line_no
            pending = None
        if _SUMMARY_ROW.fullmatch(line) or len(_SIDED_VALUE.findall(line)) >= 2:
            continue
        if found_rate:
            if pending is None or pending.currency != found_rate["currency"]:
                pairing_failure = pairing_failure or line_no
            else:
                pending.rate = Decimal(found_rate["rate"].replace(",", "."))
            pending = None
            continue
        if found := _CARD.fullmatch(line):
            card = found["last4"]
            if card not in cards:
                cards.append(card)
            continue
        foreign = _FOREIGN_ROW.fullmatch(line)
        row = foreign or _PLAIN_ROW.fullmatch(line)
        if row is None:
            if _ENDS_WITH_AMOUNT.search(line):
                unrecognized = unrecognized or line_no
            continue
        amount = _cents(row["euros"]) * (-1 if row["side"] == "Af" else 1)
        if foreign:
            pending = _Foreign(
                line_no, _cents(row["foreign"]), _cents(row["euros"]), row["currency"]
            )
            foreign_rows.append(pending)
        if _CARRIED.search(row["description"]):
            carried += amount
        else:
            booked_on = _resolve_date(int(row["day2"]), _month(row["month2"]), statement_date)
            rows.append(
                ParsedRow(
                    booked_on=booked_on,
                    amount_cents=amount,
                    balance_after_cents=None,
                    description=row["description"],
                    raw_description=row["description"],
                    balance_before_cents=None,
                    line_no=line_no,
                    transacted_on=_resolve_transacted(
                        int(row["day1"]), _month(row["month1"]), booked_on
                    ),
                    card_identifier=card,
                )
            )
    cursor.line_no = None
    if pending is not None:
        pairing_failure = pairing_failure or pending.line_no
    if pairing_failure is not None:
        raise StatementFormatError(Check.FX_PAIRING, pairing_failure)
    for item in foreign_rows:
        if item.rate is None or item.rate <= 0:
            raise StatementFormatError(Check.FX_RATE, item.line_no)
        if abs(Decimal(item.foreign_cents) / item.rate - item.euros_cents) > 1:
            raise StatementFormatError(Check.FX_RATE, item.line_no)
    if unrecognized is not None:
        raise StatementFormatError(Check.UNRECOGNIZED_ROW, unrecognized)
    for parsed in rows:
        # A purchase takes its year from its booking, so only a booking past the statement fails.
        if parsed.transacted_on is None or not (
            parsed.transacted_on <= parsed.booked_on <= statement_date
        ):
            raise StatementFormatError(Check.DATES, parsed.line_no)
    if sum(-row.amount_cents for row in rows if row.amount_cents < 0) != spending:
        raise StatementFormatError(Check.SPENDING)
    if sum(row.amount_cents for row in rows if row.amount_cents > 0) + carried != payments:
        raise StatementFormatError(Check.PAYMENTS)
    if previous + payments - spending != new:
        raise StatementFormatError(Check.BALANCE)
    return Statement(
        statement_date=statement_date,
        volgnummer=volgnummer,
        cards=tuple(cards),
        previous_balance_cents=previous,
        payments_cents=payments,
        spending_cents=spending,
        new_balance_cents=new,
        carried_cents=carried,
        rows=tuple(rows),
    )


def _find_header(text: list[str]) -> tuple[date, int]:
    """The statement date and volgnummer, from the line after the first label row."""
    for index, line in enumerate(text[:-1]):
        if _HEADER_LABEL.search(line) and (found := _HEADER_VALUE.fullmatch(text[index + 1])):
            try:
                parsed = date(int(found["year"]), _month(found["month"]), int(found["day"]))
            except ValueError:
                break
            return parsed, int(found["volgnummer"])
    raise StatementFormatError(Check.HEADER)


def _find_summary(text: list[str]) -> tuple[int, int, int, int]:
    """The summary box's four amounts; every later copy must equal the first."""
    first: tuple[int, int, int, int] | None = None
    for index, line in enumerate(text):
        if not _SUMMARY_LABEL.search(line):
            continue
        found = _summary_values(text[index + 1]) if index + 1 < len(text) else None
        if first is None:
            if found is None:
                # The amount row's number when there is one, else the label's.
                raise StatementFormatError(
                    Check.SUMMARY, index + 2 if index + 1 < len(text) else index + 1
                )
            first = found
        elif found != first:
            raise StatementFormatError(Check.SUMMARY_REPEAT, index + 1)
    if first is None:
        raise StatementFormatError(Check.SUMMARY)
    return first
