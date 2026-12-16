"""Synthetic ICS statements as PDFs, with the balances and number a test needs."""

from dataclasses import replace
from datetime import date

from app.ics_synth import Shape, StatementModel, Variant, make_model, render_lines
from tests.pdf_helpers import statement_pdf


def model_of(
    volgnummer: int,
    previous_cents: int | None = None,
    *,
    seed: int = 1,
    shape: Shape = Shape.STANDARD,
) -> StatementModel:
    """A synthetic statement with this number, and this previous balance when one is given."""
    model = replace(make_model(seed, shape), volgnummer=volgnummer)
    if previous_cents is not None:
        model = replace(model, previous_balance_cents=previous_cents)
    return model


def pdf_for(model: StatementModel, variant: Variant = Variant.PLAIN) -> bytes:
    """The model as a statement PDF."""
    return statement_pdf(render_lines(model, variant))


def empty_model(volgnummer: int, previous_cents: int = 0) -> StatementModel:
    """A statement with one card and no rows at all."""
    return StatementModel(date(2026, 3, 10), volgnummer, ("1234",), previous_cents, (), ((),))
