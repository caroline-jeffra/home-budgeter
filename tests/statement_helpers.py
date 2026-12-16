"""Synthetic ICS statements as PDFs, with the balances and number a test needs."""

from dataclasses import replace
from datetime import date

from app.ics_synth import ModelRow, Shape, StatementModel, Variant, make_model, render_lines
from tests.pdf_helpers import statement_pdf


def moved(model: StatementModel, statement_date: date) -> StatementModel:
    """The model dated `statement_date`, every row moved by the same number of days."""
    shift = statement_date - model.statement_date

    def rows(found: tuple[ModelRow, ...]) -> tuple[ModelRow, ...]:
        return tuple(
            replace(row, transacted_on=row.transacted_on + shift, booked_on=row.booked_on + shift)
            for row in found
        )

    return replace(
        model,
        statement_date=statement_date,
        account_rows=rows(model.account_rows),
        card_rows=tuple(rows(card) for card in model.card_rows),
    )


def model_of(
    volgnummer: int,
    previous_cents: int | None = None,
    *,
    seed: int = 1,
    shape: Shape = Shape.STANDARD,
    year: int = 2026,
) -> StatementModel:
    """A synthetic statement with this number, dated the 15th of the month the number names in
    `year`, and with this previous balance when one is given."""
    model = moved(make_model(seed, shape), date(year, volgnummer, 15))
    model = replace(model, volgnummer=volgnummer)
    if previous_cents is not None:
        model = replace(model, previous_balance_cents=previous_cents)
    return model


def pdf_for(model: StatementModel, variant: Variant = Variant.PLAIN) -> bytes:
    """The model as a statement PDF."""
    return statement_pdf(render_lines(model, variant))


def empty_model(volgnummer: int, previous_cents: int = 0) -> StatementModel:
    """A statement with one card and no rows at all."""
    return StatementModel(date(2026, 3, 10), volgnummer, ("1234",), previous_cents, (), ((),))
