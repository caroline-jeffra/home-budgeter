"""Synthetic ICS statements as text lines: seeded, deterministic, in the real layout.

Pure text, no PDF library. `render_lines` writes a model the way a statement's text layer
reads, `expected_statement` says what parsing those lines must give back."""

import random
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

from app.ics import Check, Statement
from app.ingest import ParsedRow

PAGE_LINES = 40
"""Lines on one page, footer included. A PDF writer paginates at the same count."""
FOOTER = (
    "Bestedingslimiet Minimaal te betalen bedrag",
    "€ 3.000,00 € 25,00",
    "Zie de voorwaarden op de achterzijde van dit overzicht.",
)
TITLE = (
    "Overzicht van uw creditcard",
    "Postbus 1 - 1234 AB Stad (Tel: 088) bij incasso:",
)
NBSP = " "
MONTH_WORDS = (
    "januari",
    "februari",
    "maart",
    "april",
    "mei",
    "juni",
    "juli",
    "augustus",
    "september",
    "oktober",
    "november",
    "december",
)
MONTH_ABBREVIATIONS = (
    "jan.",
    "feb.",
    "mrt.",
    "apr.",
    "mei",
    "jun.",
    "jul.",
    "aug.",
    "sep.",
    "okt.",
    "nov.",
    "dec.",
)
SHOPS = (
    "ALBERT HEIJN 1234 AMSTERDAM",
    "Café de Jaren Amsterdam",
    "NS REIZIGERS UTRECHT",
    "Bol.com Utrecht",
    "Spotify Stockholm",
    "HEMA Rotterdam",
    "Coolblue B.V. Rotterdam",
    "Restaurant Het Bosch Haarlem",
)
FOREIGN_SHOPS = (
    "AIRBNB * HM8A2B3 LUXEMBOURG",
    "Hotel Alpenblick Zürich",
    "Pharmacy 24 London",
    "SJ Stockholm",
    "Konbini Shibuya Tokyo",
)
CURRENCIES = ("USD", "GBP", "CHF", "SEK", "JPY")
HOLDER = "Mw. T. Testpersoon"
VORIG_SALDO = "VORIG SALDO"
PAYMENT = "IDEAL BETALING, DANK U"


class Variant(StrEnum):
    """How a line's spaces are written."""

    PLAIN = "plain"
    SPACED = "spaced"
    """Extra spaces and non-breaking spaces between words."""


class Shape(StrEnum):
    """The statement shapes the generator can be asked for."""

    STANDARD = "standard"
    TWO_PAGE = "two_page"
    """Two or more pages, two cards, foreign rows, a refund and a carried credit."""
    CREDIT_BALANCE = "credit_balance"
    ZERO_SPEND = "zero_spend"
    EMPTY_CARD = "empty_card"
    DECEMBER_ON_JANUARY = "december_on_january"


@dataclass(frozen=True)
class Foreign:
    """The foreign side of a row: its amount, currency and rate in foreign per euro."""

    amount_cents: int
    currency: str
    rate: Decimal


@dataclass(frozen=True)
class ModelRow:
    """One row as the statement prints it. `amount_cents` is negative for `Af`."""

    transacted_on: date
    booked_on: date
    description: str
    amount_cents: int
    foreign: Foreign | None = None
    carried: bool = False


@dataclass(frozen=True)
class StatementModel:
    """Everything a statement is built from; totals are derived from the rows."""

    statement_date: date
    volgnummer: int
    cards: tuple[str, ...]
    previous_balance_cents: int
    account_rows: tuple[ModelRow, ...]
    card_rows: tuple[tuple[ModelRow, ...], ...]
    repeat_card_header: bool = False
    """Whether a page break inside a card's rows repeats that card's header on the new page."""

    @property
    def rows(self) -> tuple[ModelRow, ...]:
        """Every row in print order: account-level first, then each card's."""
        return (*self.account_rows, *(row for rows in self.card_rows for row in rows))

    @property
    def payments_cents(self) -> int:
        return sum(row.amount_cents for row in self.rows if row.amount_cents > 0)

    @property
    def spending_cents(self) -> int:
        return -sum(row.amount_cents for row in self.rows if row.amount_cents < 0)

    @property
    def carried_cents(self) -> int:
        return sum(row.amount_cents for row in self.rows if row.carried)

    @property
    def new_balance_cents(self) -> int:
        return self.previous_balance_cents + self.payments_cents - self.spending_cents


def format_euros(cents: int) -> str:
    """Cents as Dutch euros without sign, like 123456 as '1.234,56'."""
    whole, fraction = divmod(abs(cents), 100)
    return f"{whole:,}".replace(",", ".") + f",{fraction:02d}"


def euros_for(foreign_cents: int, rate: Decimal) -> int:
    """The euro cents a foreign amount is worth at `rate` foreign per euro, half up."""
    euros = (Decimal(foreign_cents) / rate).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(euros)


def format_rate(rate: Decimal) -> str:
    """An exchange rate as printed: a comma and at least four decimals, like '160,0000'."""
    exponent = rate.as_tuple().exponent
    decimals = max(4, -exponent if isinstance(exponent, int) else 4)
    return f"{rate:.{decimals}f}".replace(".", ",")


def _date_text(day: date) -> str:
    return f"{day.day:02d} {MONTH_ABBREVIATIONS[day.month - 1]}"


def _row_lines(row: ModelRow) -> list[str]:
    dates = f"{_date_text(row.transacted_on)} {_date_text(row.booked_on)}"
    side = "Af" if row.amount_cents < 0 else "Bij"
    euros = format_euros(row.amount_cents)
    if row.foreign is None:
        return [f"{dates} {row.description} {euros} {side}"]
    foreign = row.foreign
    return [
        f"{dates} {row.description} {format_euros(foreign.amount_cents)} {foreign.currency} "
        f"{euros} {side}",
        f"Wisselkoers {foreign.currency} {format_rate(foreign.rate)}",
    ]


def _balance_value(cents: int) -> str:
    if cents == 0:
        return "€ 0,00"
    return f"€ {format_euros(cents)} {'Af' if cents < 0 else 'Bij'}"


def _flow_value(cents: int, side: str) -> str:
    return "€ 0,00" if cents == 0 else f"€ {format_euros(cents)} {side}"


def _head(model: StatementModel, page: int, pages: int) -> list[str]:
    previous, new = model.previous_balance_cents, model.new_balance_cents
    lines = list(TITLE) if page == 1 else []
    lines += [
        "Datum Klant-nummer Volgnummer Pagina",
        f"{model.statement_date.day:02d} {MONTH_WORDS[model.statement_date.month - 1]} "
        f"{model.statement_date.year} 12345678901 {model.volgnummer} {page} van {pages}",
        f"Vorig {'tegoed' if previous >= 0 else 'openstaand saldo'} "
        "Totaal ontvangen betalingen Totaal nieuwe uitgaven "
        f"Nieuw {'tegoed' if new >= 0 else 'openstaand saldo'}",
        " ".join(
            (
                _balance_value(previous),
                _flow_value(model.payments_cents, "Bij"),
                _flow_value(model.spending_cents, "Af"),
                _balance_value(new),
            )
        ),
        "Datum Datum Omschrijving Bedrag Munt Bedrag",
    ]
    return lines


@dataclass(frozen=True)
class Layout:
    """Rendered lines and the 1-based line number of each model row, in `rows` order."""

    lines: tuple[str, ...]
    row_lines: tuple[int, ...]


def _card_header(card: str) -> list[str]:
    return [f"Uw Card met als laatste vier cijfers {card}", HOLDER]


def _paginate(model: StatementModel, pages: int) -> tuple[Layout, int]:
    lines: list[str] = []
    row_lines: list[int] = []
    page = 0
    page_start = 0

    def open_page(repeat: str | None = None) -> None:
        nonlocal page, page_start
        page += 1
        page_start = len(lines)
        lines.extend(_head(model, page, pages))
        if repeat is not None:
            lines.extend(_card_header(repeat))

    def place(item: list[str], card: str | None = None) -> int:
        if len(lines) - page_start + len(item) + len(FOOTER) > PAGE_LINES:
            lines.extend(FOOTER)
            open_page(card if model.repeat_card_header else None)
        first = len(lines) + 1
        lines.extend(item)
        return first

    open_page()
    for row in model.account_rows:
        row_lines.append(place(_row_lines(row)))
    for card, rows in zip(model.cards, model.card_rows, strict=True):
        place(_card_header(card))
        for row in rows:
            row_lines.append(place(_row_lines(row), card))
    lines.extend(FOOTER)
    return Layout(tuple(lines), tuple(row_lines)), page


def layout(model: StatementModel) -> Layout:
    """The plain lines of `model` and where its rows sit."""
    result, pages = _paginate(model, 1)
    if pages > 1:
        result, _ = _paginate(model, pages)
    return result


def _respace(line: str, offset: int) -> str:
    """Rewrite each space as one, two or a non-breaking space, in a fixed rotation."""
    spaces = (" ", "  ", NBSP, f" {NBSP}")
    out: list[str] = []
    count = offset
    for char in line:
        if char == " ":
            out.append(spaces[count % len(spaces)])
            count += 1
        else:
            out.append(char)
    return "".join(out)


def render_lines(model: StatementModel, variant: Variant = Variant.PLAIN) -> list[str]:
    """The statement's text lines, as a PDF's text layer reads them."""
    lines = layout(model).lines
    if variant is Variant.PLAIN:
        return list(lines)
    return [_respace(line, number) for number, line in enumerate(lines)]


def expected_statement(model: StatementModel) -> Statement:
    """What parsing `render_lines(model)` must give, in either variant."""
    where = layout(model).row_lines
    cards: list[str | None] = [None] * len(model.account_rows)
    for card, rows in zip(model.cards, model.card_rows, strict=True):
        cards.extend([card] * len(rows))
    parsed = tuple(
        ParsedRow(
            booked_on=row.booked_on,
            amount_cents=row.amount_cents,
            balance_after_cents=None,
            description=row.description,
            raw_description=row.description,
            balance_before_cents=None,
            line_no=line_no,
            transacted_on=row.transacted_on,
            card_identifier=card,
        )
        for row, line_no, card in zip(model.rows, where, cards, strict=True)
        if not row.carried
    )
    return Statement(
        statement_date=model.statement_date,
        volgnummer=model.volgnummer,
        cards=model.cards,
        previous_balance_cents=model.previous_balance_cents,
        payments_cents=model.payments_cents,
        spending_cents=model.spending_cents,
        new_balance_cents=model.new_balance_cents,
        carried_cents=model.carried_cents,
        rows=parsed,
    )


def _spend_cents(rng: random.Random) -> int:
    if rng.random() < 0.1:
        return rng.randint(100_000, 500_000)
    return rng.randint(1, 30_000)


def _foreign_row(rng: random.Random, booked_on: date) -> ModelRow:
    currency = rng.choice(CURRENCIES)
    rate = Decimal(rng.randint(8_000, 20_000)) / 10_000
    if currency == "JPY":
        rate = Decimal(rng.randint(1_400_000, 1_800_000)) / 10_000
    foreign_cents = rng.randint(100, 90_000)
    return ModelRow(
        booked_on - timedelta(days=rng.randint(0, 3)),
        booked_on,
        rng.choice(FOREIGN_SHOPS),
        -euros_for(foreign_cents, rate),
        Foreign(foreign_cents, currency, rate),
    )


def _card_rows(
    rng: random.Random, statement_date: date, count: int, *, refunds: bool, foreign: bool
) -> tuple[ModelRow, ...]:
    rows: list[ModelRow] = []
    for _ in range(count):
        booked_on = statement_date - timedelta(days=rng.randint(0, 40))
        roll = rng.random()
        if foreign and roll < 0.25:
            rows.append(_foreign_row(rng, booked_on))
        elif refunds and roll < 0.35:
            # A refund can carry a purchase date long before its booking date.
            old = booked_on - timedelta(days=rng.randint(0, 120))
            rows.append(ModelRow(old, booked_on, rng.choice(SHOPS), _spend_cents(rng)))
        else:
            purchased = booked_on - timedelta(days=rng.randint(0, 3))
            rows.append(ModelRow(purchased, booked_on, rng.choice(SHOPS), -_spend_cents(rng)))
    return tuple(sorted(rows, key=lambda row: row.booked_on))


def make_model(seed: int, shape: Shape = Shape.STANDARD) -> StatementModel:
    """A statement of `shape`: the same for the same seed and shape."""
    rng = random.Random(seed)
    year = rng.randint(2025, 2028)
    statement_date = date(year, rng.randint(1, 12), rng.randint(1, 28))
    if shape is Shape.DECEMBER_ON_JANUARY:
        statement_date = date(year + 1, 1, rng.randint(8, 25))
    card_count = 2 if shape in (Shape.TWO_PAGE, Shape.EMPTY_CARD) else rng.randint(1, 2)
    cards = tuple(str(digits) for digits in rng.sample(range(1000, 10_000), card_count))
    counts = [rng.randint(1, 8) for _ in cards]
    if shape is Shape.TWO_PAGE:
        counts = [rng.randint(11, 13) for _ in cards]
    if shape is Shape.EMPTY_CARD:
        counts[-1] = 0
    spendable = shape is not Shape.ZERO_SPEND
    card_rows = tuple(
        _card_rows(
            rng,
            statement_date,
            count,
            refunds=shape in (Shape.TWO_PAGE, Shape.STANDARD) and spendable,
            foreign=spendable,
        )
        for count in counts
    )
    if shape is Shape.ZERO_SPEND:
        card_rows = tuple(() for _ in cards)
    if shape is Shape.TWO_PAGE:
        card_rows = _ensure_features(rng, statement_date, card_rows)
    previous = -rng.randint(0, 200_000) if shape is not Shape.CREDIT_BALANCE else 0
    due = statement_date - timedelta(days=rng.randint(5, 25))
    account: list[ModelRow] = []
    if previous < 0:
        account.append(ModelRow(due, due, PAYMENT, -previous))
    if shape is Shape.TWO_PAGE or (shape is Shape.STANDARD and rng.random() < 0.3):
        carried_on = statement_date - timedelta(days=30)
        account.append(
            ModelRow(carried_on, carried_on, VORIG_SALDO, rng.randint(1, 20_000), carried=True)
        )
    model = StatementModel(
        statement_date, rng.randint(1, 12), cards, previous, tuple(account), card_rows
    )
    if shape is Shape.CREDIT_BALANCE:
        # A large payment on top, so the new balance is a credit.
        extra = model.spending_cents + rng.randint(1, 50_000)
        model = StatementModel(
            statement_date,
            model.volgnummer,
            cards,
            previous,
            (*account, ModelRow(due, due, PAYMENT, extra)),
            card_rows,
        )
    if shape is Shape.TWO_PAGE and rng.random() < 0.5:
        model = replace(model, repeat_card_header=True)
    return model


def _ensure_features(
    rng: random.Random, statement_date: date, card_rows: tuple[tuple[ModelRow, ...], ...]
) -> tuple[tuple[ModelRow, ...], ...]:
    """Make sure the first card has a plain purchase booked after it was made, a foreign
    row and a refund, whatever the dice gave."""
    first = list(card_rows[0])
    booked_on = statement_date - timedelta(days=12)
    first.append(ModelRow(booked_on - timedelta(days=2), booked_on, SHOPS[0], -_spend_cents(rng)))
    first.append(_foreign_row(rng, booked_on))
    first.append(ModelRow(booked_on - timedelta(days=40), booked_on, SHOPS[1], _spend_cents(rng)))
    return (tuple(sorted(first, key=lambda row: row.booked_on)), *card_rows[1:])


def model_for_seed(seed: int) -> StatementModel:
    """A statement whose shape cycles with the seed, so any run of seeds covers every shape."""
    shapes = list(Shape)
    return make_model(seed, shapes[seed % len(shapes)])


# Mutators break a rendered statement in one way each. They work on the plain variant's lines.

_ROW = re.compile(r"\d{2} \S+ \d{2} \S+ .+ (?P<euros>[\d.]+,\d{2}) (?P<side>Af|Bij)")
_FOREIGN_LINE = re.compile(r".* [A-Z]{3} [\d.]+,\d{2} Af")
_AMOUNT = re.compile(r"[\d.]+,\d{2}")
_DATES_AT_START = re.compile(r"(?P<d1>\d{2} \S+) (?P<d2>\d{2} \S+?) (?=\D)")


def _bump(euros: str) -> str:
    """The same amount plus one euro."""
    cents = int(euros.replace(".", "").replace(",", "")) + 100
    return format_euros(cents)


def _first_row(lines: Sequence[str], *, side: str, foreign: bool = False) -> int:
    for index, line in enumerate(lines):
        found = _ROW.fullmatch(line)
        if found and found["side"] == side and bool(_FOREIGN_LINE.fullmatch(line)) == foreign:
            return index
    raise ValueError("the statement has no such row")


def _summary_amount_rows(lines: Sequence[str]) -> list[int]:
    return [n + 1 for n, line in enumerate(lines) if "Totaal nieuwe uitgaven" in line]


def drop_row(lines: Sequence[str]) -> list[str]:
    """Remove a plain purchase."""
    at = _first_row(lines, side="Af")
    return [*lines[:at], *lines[at + 1 :]]


def change_amount(lines: Sequence[str]) -> list[str]:
    """Add a euro to a plain purchase."""
    at = _first_row(lines, side="Af")
    found = _ROW.fullmatch(lines[at])
    assert found is not None
    changed = lines[at][: found.start("euros")] + _bump(found["euros"]) + " Af"
    return [*lines[:at], changed, *lines[at + 1 :]]


def change_payment(lines: Sequence[str]) -> list[str]:
    """Add a euro to a payment row."""
    at = _first_row(lines, side="Bij")
    found = _ROW.fullmatch(lines[at])
    assert found is not None
    changed = lines[at][: found.start("euros")] + _bump(found["euros"]) + " Bij"
    return [*lines[:at], changed, *lines[at + 1 :]]


def _edit_summary_value(row: str, position: int, side_default: str) -> str:
    """Add a euro to the `position`th value of a summary amount row."""
    values = list(re.finditer(r"\u20ac ([\d.]+,\d{2})( Af| Bij)?", row))
    value = values[position]
    side = value[2] or side_default
    replaced = f"\u20ac {_bump(value[1])}{side}"
    return row[: value.start()] + replaced + row[value.end() :]


def _flip_summary_side(row: str, position: int) -> str:
    """Give the `position`th value of a summary amount row the opposite side."""
    value = list(re.finditer(r"\u20ac ([\d.]+,\d{2})( Af| Bij)?", row))[position]
    opposite = {" Bij": " Af", " Af": " Bij", None: " Bij" if position == 2 else " Af"}
    flipped = opposite[value[2]]
    return row[: value.start()] + f"\u20ac {value[1]}{flipped}" + row[value.end() :]


def flip_payments_side(lines: Sequence[str]) -> list[str]:
    """Write the payments received on every copy of the summary as `Af`."""
    out = list(lines)
    for at in _summary_amount_rows(lines):
        out[at] = _flip_summary_side(out[at], 1)
    return out


def flip_spending_side(lines: Sequence[str]) -> list[str]:
    """Write the new spending on every copy of the summary as `Bij`."""
    out = list(lines)
    for at in _summary_amount_rows(lines):
        out[at] = _flip_summary_side(out[at], 2)
    return out


def shift_previous_balance(lines: Sequence[str]) -> list[str]:
    """Add a euro to the previous balance on every copy of the summary."""
    out = list(lines)
    for at in _summary_amount_rows(lines):
        out[at] = _edit_summary_value(out[at], 0, " Bij")
    return out


def unequal_summary_copy(lines: Sequence[str]) -> list[str]:
    """Add a euro to the spending on the last copy of the summary only."""
    at = _summary_amount_rows(lines)[-1]
    if at == _summary_amount_rows(lines)[0]:
        raise ValueError("the statement has one summary")
    out = list(lines)
    out[at] = _edit_summary_value(out[at], 2, " Af")
    return out


def missing_summary(lines: Sequence[str]) -> list[str]:
    """Remove every summary box."""
    gone = {n for at in _summary_amount_rows(lines) for n in (at - 1, at)}
    return [line for n, line in enumerate(lines) if n not in gone]


def missing_header(lines: Sequence[str]) -> list[str]:
    """Remove the label row above every statement date line."""
    return [line for line in lines if not line.startswith("Datum Klant-nummer")]


def bad_rate(lines: Sequence[str]) -> list[str]:
    """Replace one exchange rate with one that does not match its row."""
    at = next(n for n, line in enumerate(lines) if line.startswith("Wisselkoers "))
    currency = lines[at].split()[1]
    return [*lines[:at], f"Wisselkoers {currency} 9,9999", *lines[at + 1 :]]


def orphan_rate(lines: Sequence[str]) -> list[str]:
    """Add an exchange rate line after a plain purchase."""
    at = _first_row(lines, side="Af")
    return [*lines[: at + 1], "Wisselkoers USD 1,0000", *lines[at + 1 :]]


def missing_rate(lines: Sequence[str]) -> list[str]:
    """Remove one exchange rate line."""
    at = next(n for n, line in enumerate(lines) if line.startswith("Wisselkoers "))
    return [*lines[:at], *lines[at + 1 :]]


def unrecognized_line(lines: Sequence[str]) -> list[str]:
    """Add a line that ends in an amount and `Af` but has no dates."""
    at = next(n for n, line in enumerate(lines) if line == HOLDER)
    return [*lines[: at + 1], "Onbekende regel zonder datums 12,00 Af", *lines[at + 1 :]]


def booked_after_statement(lines: Sequence[str]) -> list[str]:
    """Book a purchase on the day after the statement date. The parser resolves a purchase
    date relative to its booking, so a booking past the statement is how dates go wrong.

    The late day stays in the statement's month, so the year roll cannot hide it: on a
    statement dated the 28th the statement moves to the 27th and the purchase books on the 28th.
    """
    header = next(n for n, line in enumerate(lines) if line.startswith("Datum Klant-nummer")) + 1
    day, month_word, rest = lines[header].split(" ", 2)
    month = MONTH_WORDS.index(month_word)
    late_day = int(day) + 1
    out = list(lines)
    if late_day > 28:
        late_day = int(day)
        out[header] = f"{late_day - 1:02d} {month_word} {rest}"
    late = f"{late_day:02d} {MONTH_ABBREVIATIONS[month]}"
    at = _first_row(out, side="Af")
    dates = _DATES_AT_START.match(out[at])
    assert dates is not None
    out[at] = f"{dates['d1']} {late} {out[at][dates.end() :]}"
    return out


def impossible_date(lines: Sequence[str]) -> list[str]:
    """Give a row a purchase date that does not exist."""
    at = _first_row(lines, side="Af")
    _, _, rest = lines[at].split(" ", 2)
    return [*lines[:at], f"31 feb. {rest}", *lines[at + 1 :]]


MUTATORS: tuple[tuple[Callable[[Sequence[str]], list[str]], Check], ...] = (
    (missing_header, Check.HEADER),
    (missing_summary, Check.SUMMARY),
    (flip_payments_side, Check.SUMMARY),
    (flip_spending_side, Check.SUMMARY),
    (unequal_summary_copy, Check.SUMMARY_REPEAT),
    (orphan_rate, Check.FX_PAIRING),
    (missing_rate, Check.FX_PAIRING),
    (bad_rate, Check.FX_RATE),
    (unrecognized_line, Check.UNRECOGNIZED_ROW),
    (booked_after_statement, Check.DATES),
    (drop_row, Check.SPENDING),
    (change_amount, Check.SPENDING),
    (change_payment, Check.PAYMENTS),
    (shift_previous_balance, Check.BALANCE),
    (impossible_date, Check.UNREADABLE),
)
"""Each mutator with the check that must reject its output."""
