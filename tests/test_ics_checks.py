"""Tests for every check: a mutator built to break it, and a clean statement that passes."""

from collections.abc import Callable, Sequence

import pytest

import app.ics
from app.ics import Check, StatementFormatError, extract_lines, parse_statement
from app.ics_synth import (
    MUTATORS,
    Shape,
    bad_rate,
    booked_after_statement,
    flip_payments_side,
    flip_spending_side,
    impossible_date,
    make_model,
    render_lines,
)

HAS_LINE = {
    Check.SUMMARY_REPEAT,
    Check.FX_PAIRING,
    Check.FX_RATE,
    Check.UNRECOGNIZED_ROW,
    Check.DATES,
    Check.UNREADABLE,
}
HAS_LINE_MUTATORS = {flip_payments_side, flip_spending_side}
"""Mutators whose check can also be raised without a line, but not by these."""
SEEDS = range(8)


@pytest.mark.parametrize("seed", SEEDS)
def test_an_unmutated_statement_passes_every_check(seed: int) -> None:
    parse_statement(render_lines(make_model(seed, Shape.TWO_PAGE)))


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize(
    ("mutate", "check"), MUTATORS, ids=[f"{m.__name__}-{c.value}" for m, c in MUTATORS]
)
def test_a_mutator_raises_its_check(
    mutate: Callable[[Sequence[str]], list[str]], check: Check, seed: int
) -> None:
    lines = mutate(render_lines(make_model(seed, Shape.TWO_PAGE)))
    with pytest.raises(StatementFormatError) as raised:
        parse_statement(lines)
    assert raised.value.check is check
    assert (raised.value.line_no is not None) == (check in HAS_LINE or mutate in HAS_LINE_MUTATORS)


def test_every_check_has_a_mutator() -> None:
    assert {check for _, check in MUTATORS} == set(Check)


def test_the_line_number_is_the_mutated_line() -> None:
    lines = bad_rate(render_lines(make_model(1, Shape.TWO_PAGE)))
    with pytest.raises(StatementFormatError) as raised:
        parse_statement(lines)
    assert raised.value.line_no is not None
    assert "9,9999" not in lines[raised.value.line_no - 1]  # the foreign row, not its rate
    assert "Wisselkoers" in lines[raised.value.line_no]

    lines = impossible_date(render_lines(make_model(1, Shape.TWO_PAGE)))
    with pytest.raises(StatementFormatError) as raised:
        parse_statement(lines)
    assert raised.value.line_no is not None
    assert lines[raised.value.line_no - 1].startswith("31 feb.")


def test_a_corrupt_pdf_is_unreadable() -> None:
    for corrupt in (b"", b"not a pdf at all", b"%PDF-1.7\ngarbage"):
        with pytest.raises(StatementFormatError) as raised:
            extract_lines(corrupt)
        assert raised.value.check is Check.UNREADABLE
        assert raised.value.line_no is None


def test_anything_pdfium_raises_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    def hostile(pdf: bytes) -> list[str]:
        raise RuntimeError("not a PdfiumError")

    monkeypatch.setattr(app.ics, "_extract_lines", hostile)
    with pytest.raises(StatementFormatError) as raised:
        extract_lines(b"%PDF-1.7")
    assert (raised.value.check, raised.value.__context__) == (Check.UNREADABLE, None)


def test_an_impossible_statement_date_is_a_header_failure() -> None:
    lines = [
        "Datum Klant-nummer Volgnummer Pagina",
        "31 februari 2027 12345678901 1 1 van 1",
    ]
    with pytest.raises(StatementFormatError) as raised:
        parse_statement(lines)
    assert raised.value.check is Check.HEADER


@pytest.mark.parametrize("volgnummer", [0, 13])
def test_a_volgnummer_outside_1_to_12_is_a_header_failure(volgnummer: int) -> None:
    lines = [
        "Datum Klant-nummer Volgnummer Pagina",
        f"15 maart 2027 12345678901 {volgnummer} 1 van 1",
    ]
    with pytest.raises(StatementFormatError) as raised:
        parse_statement(lines)
    assert raised.value.check is Check.HEADER


def test_only_a_format_error_leaves_parse_statement() -> None:
    for junk in ([], [""], ["Datum Volgnummer"], ["x" * 10] * 3, ["​"]):
        with pytest.raises(StatementFormatError):
            parse_statement(junk)


def test_29_february_on_a_common_year_statement_is_unreadable_at_its_line() -> None:
    lines = [
        "Datum Klant-nummer Volgnummer Pagina",
        "15 maart 2027 12345678901 1 1 van 1",
        "Vorig tegoed Totaal ontvangen betalingen Totaal nieuwe uitgaven Nieuw openstaand saldo",
        "\u20ac 0,00 \u20ac 0,00 \u20ac 1,00 Af \u20ac 1,00 Af",
        "29 feb. 01 mrt. Webshop 1,00 Af",
    ]
    with pytest.raises(StatementFormatError) as raised:
        parse_statement(lines)
    assert (raised.value.check, raised.value.line_no) == (Check.UNREADABLE, 5)


def test_a_flipped_summary_side_names_the_summary_amount_line() -> None:
    for flip in (flip_payments_side, flip_spending_side):
        lines = flip(render_lines(make_model(1, Shape.TWO_PAGE)))
        with pytest.raises(StatementFormatError) as raised:
            parse_statement(lines)
        assert raised.value.line_no is not None
        assert "Totaal nieuwe uitgaven" in lines[raised.value.line_no - 2]


@pytest.mark.parametrize("shape", [shape for shape in Shape if shape is not Shape.ZERO_SPEND])
def test_a_booking_after_the_statement_fails_dates_for_every_statement_day(shape: Shape) -> None:
    days = set()
    for seed in range(300):
        model = make_model(seed, shape)
        try:
            lines = booked_after_statement(render_lines(model))
        except ValueError:  # no plain spending row to move
            continue
        days.add(model.statement_date.day)
        with pytest.raises(StatementFormatError) as raised:
            parse_statement(lines)
        assert raised.value.check is Check.DATES, (seed, model.statement_date)
    assert 28 in days or shape is Shape.DECEMBER_ON_JANUARY
