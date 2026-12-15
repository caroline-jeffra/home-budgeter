"""Tests for `parse_statement` against generated statements, and for `_resolve_date`."""

from datetime import date

import pytest

from app.ics import _resolve_date, _resolve_transacted, parse_statement
from app.ics_synth import (
    Shape,
    Variant,
    expected_statement,
    make_model,
    model_for_seed,
    render_lines,
)


@pytest.mark.parametrize("variant", list(Variant))
@pytest.mark.parametrize("seed", range(50))
def test_a_generated_statement_parses_back_to_its_model(seed: int, variant: Variant) -> None:
    model = model_for_seed(seed)
    assert parse_statement(render_lines(model, variant)) == expected_statement(model)


@pytest.mark.parametrize("variant", list(Variant))
@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("shape", list(Shape))
def test_every_shape_parses_back_to_its_model(shape: Shape, seed: int, variant: Variant) -> None:
    model = make_model(seed, shape)
    assert parse_statement(render_lines(model, variant)) == expected_statement(model)


def test_resolve_date_uses_the_statement_year() -> None:
    assert _resolve_date(14, 3, date(2026, 3, 15)) == date(2026, 3, 14)
    assert _resolve_date(2, 1, date(2026, 3, 15)) == date(2026, 1, 2)


def test_resolve_date_rolls_a_later_month_back_a_year() -> None:
    assert _resolve_date(28, 12, date(2027, 1, 9)) == date(2026, 12, 28)
    assert _resolve_date(16, 4, date(2026, 3, 15)) == date(2025, 4, 16)


def test_resolve_date_keeps_29_february_in_a_leap_year() -> None:
    assert _resolve_date(29, 2, date(2028, 3, 1)) == date(2028, 2, 29)
    assert _resolve_date(29, 2, date(2029, 1, 10)) == date(2028, 2, 29)


def test_resolve_date_rejects_29_february_in_a_common_year() -> None:
    with pytest.raises(ValueError):
        _resolve_date(29, 2, date(2027, 3, 1))


def test_resolve_transacted_is_relative_to_the_booking() -> None:
    assert _resolve_transacted(25, 3, date(2025, 3, 3)) == date(2024, 3, 25)
    assert _resolve_transacted(2, 3, date(2025, 3, 3)) == date(2025, 3, 2)
    assert _resolve_transacted(3, 3, date(2025, 3, 3)) == date(2025, 3, 3)
    assert _resolve_transacted(28, 12, date(2027, 1, 3)) == date(2026, 12, 28)


def test_resolve_transacted_keeps_29_february_in_a_leap_year() -> None:
    assert _resolve_transacted(29, 2, date(2028, 3, 1)) == date(2028, 2, 29)


def test_resolve_transacted_rejects_29_february_before_a_common_year_booking() -> None:
    with pytest.raises(ValueError):
        _resolve_transacted(29, 2, date(2029, 3, 1))
