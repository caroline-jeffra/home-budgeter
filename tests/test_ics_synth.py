"""Tests for the synthetic ICS statement generator: seeded, deterministic, self-consistent."""

import re
from dataclasses import replace
from decimal import Decimal

import pytest

from app.ics import parse_statement
from app.ics_synth import (
    FOOTER,
    PAGE_LINES,
    TOP_UP,
    Foreign,
    ModelRow,
    Shape,
    StatementModel,
    Variant,
    euros_for,
    expected_statement,
    format_euros,
    format_rate,
    layout,
    make_model,
    model_for_seed,
    render_lines,
)

SEEDS = range(50)
VALUE = re.compile(r"€ (?P<euros>[\d.]+,\d{2})(?: (?P<side>Af|Bij))?")


def _cents(euros: str) -> int:
    return int(euros.replace(".", "").replace(",", ""))


def _summary_values(lines: list[str]) -> list[tuple[int, str | None]]:
    """The four amounts of the first summary amount row, found by position after its label."""
    at = next(n for n, line in enumerate(lines) if "Totaal nieuwe uitgaven" in line)
    return [(_cents(m["euros"]), m["side"]) for m in VALUE.finditer(lines[at + 1])]


@pytest.mark.parametrize("seed", SEEDS)
def test_the_same_seed_gives_the_same_lines(seed: int) -> None:
    assert render_lines(model_for_seed(seed)) == render_lines(model_for_seed(seed))


def test_different_seeds_give_different_statements() -> None:
    assert render_lines(make_model(1)) != render_lines(make_model(2))


@pytest.mark.parametrize("seed", SEEDS)
def test_rendered_summary_totals_equal_the_rows(seed: int) -> None:
    model = model_for_seed(seed)
    previous, payments, spending, new = _summary_values(render_lines(model))
    sign = {"Af": -1, "Bij": 1, None: 0}
    assert previous[0] * sign[previous[1]] == model.previous_balance_cents
    assert payments[0] == sum(row.amount_cents for row in model.rows if row.amount_cents > 0)
    assert spending[0] == -sum(row.amount_cents for row in model.rows if row.amount_cents < 0)
    assert new[0] * sign[new[1]] == model.new_balance_cents


@pytest.mark.parametrize("seed", SEEDS)
def test_every_foreign_rows_euros_are_foreign_over_rate_to_the_cent(seed: int) -> None:
    for row in make_model(seed, Shape.TWO_PAGE).rows:
        if row.foreign is None:
            continue
        exact = Decimal(row.foreign.amount_cents) / row.foreign.rate
        assert abs(Decimal(-row.amount_cents) - exact) <= Decimal("0.5")


def test_a_foreign_row_is_followed_by_its_rate_line() -> None:
    lines = render_lines(make_model(3, Shape.TWO_PAGE))
    foreign = [n for n, line in enumerate(lines) if re.search(r" [A-Z]{3} [\d.]+,\d{2} Af$", line)]
    assert foreign
    assert all(lines[n + 1].startswith("Wisselkoers ") for n in foreign)


def test_a_two_page_statement_repeats_its_header_and_summary() -> None:
    model = make_model(1, Shape.TWO_PAGE)
    lines = render_lines(model)
    assert PAGE_LINES < len(lines) <= 2 * PAGE_LINES
    labels = [line for line in lines if "Totaal nieuwe uitgaven" in line]
    assert len(labels) >= 2
    assert sum(bool(re.search(r"\d van \d+$", line)) for line in lines) == len(labels)


@pytest.mark.parametrize("seed", range(100))
def test_a_two_page_shape_is_always_exactly_two_pages(seed: int) -> None:
    lines = render_lines(make_model(seed, Shape.TWO_PAGE))
    assert sum(line == FOOTER[-1] for line in lines) == 2


def test_a_two_page_shape_sometimes_repeats_the_card_header_on_page_two() -> None:
    header = "Uw Card met als laatste vier cijfers"
    repeats = {
        sum(line.startswith(header) for line in render_lines(make_model(seed, Shape.TWO_PAGE)))
        - len(make_model(seed, Shape.TWO_PAGE).cards)
        for seed in range(30)
    }
    assert repeats == {0, 1}


def test_no_page_runs_past_its_capacity() -> None:
    lines = render_lines(make_model(1, Shape.TWO_PAGE))
    pages: list[list[str]] = [[]]
    for line in lines:
        pages[-1].append(line)
        if line == FOOTER[-1]:
            pages.append([])
    assert not pages.pop()
    assert len(pages) == 2
    assert all(len(page) <= PAGE_LINES for page in pages)


@pytest.mark.parametrize(
    ("shape", "holds"),
    [
        (Shape.CREDIT_BALANCE, lambda m: m.new_balance_cents > 0),
        (Shape.ZERO_SPEND, lambda m: m.spending_cents == 0),
        (Shape.EMPTY_CARD, lambda m: any(not rows for rows in m.card_rows)),
        (Shape.DECEMBER_ON_JANUARY, lambda m: m.statement_date.month == 1),
        (
            Shape.TWO_PAGE,
            lambda m: any(r.description == TOP_UP for r in m.account_rows) and len(m.cards) == 2,
        ),
    ],
)
@pytest.mark.parametrize("seed", range(8))
def test_special_shapes_have_their_feature(shape: Shape, holds: "object", seed: int) -> None:
    assert callable(holds)
    assert holds(make_model(seed, shape))


def test_december_rows_land_before_the_new_year() -> None:
    model = make_model(5, Shape.DECEMBER_ON_JANUARY)
    assert any(row.booked_on.month == 12 for row in model.rows)


def test_row_line_numbers_point_at_the_row_text() -> None:
    model = make_model(4, Shape.TWO_PAGE)
    lines = render_lines(model)
    where = layout(model).row_lines
    assert len(where) == len(model.rows)
    for row, line_no in zip(model.rows, where, strict=True):
        assert row.description in lines[line_no - 1]


def test_the_spaced_variant_changes_spacing_only() -> None:
    model = make_model(2, Shape.TWO_PAGE)
    plain = render_lines(model)
    spaced = render_lines(model, Variant.SPACED)
    assert spaced != plain
    assert [re.sub(r"\s+", " ", line) for line in spaced] == plain
    assert any(" " in line for line in spaced)


def test_expected_statement_keeps_the_collection_and_top_up_rows() -> None:
    model: StatementModel = make_model(1, Shape.TWO_PAGE)
    expected = expected_statement(model)
    descriptions = [row.description for row in expected.rows]
    assert TOP_UP in descriptions
    assert len(expected.rows) == len(model.rows)
    assert expected.cards == model.cards


def test_format_euros() -> None:
    assert format_euros(5) == "0,05"
    assert format_euros(-123456) == "1.234,56"
    assert format_euros(100_000_000) == "1.000.000,00"


@pytest.mark.parametrize(("rate", "text"), [(10000, "10000,0000"), (160, "160,0000")])
def test_an_integer_exchange_rate_is_written_with_a_comma_and_parses(rate: int, text: str) -> None:
    assert format_rate(Decimal(rate)) == text
    assert format_rate(Decimal("1.5")) == "1,5000"
    assert format_rate(Decimal("0.97905")) == "0,97905"

    model = make_model(1, Shape.TWO_PAGE)
    foreign = Foreign(5_000_000, "JPY", Decimal(rate))
    swapped = False
    card_rows: list[tuple[ModelRow, ...]] = []
    for rows in model.card_rows:
        out: list[ModelRow] = []
        for row in rows:
            if row.foreign is not None and not swapped:
                row = replace(
                    row, amount_cents=-euros_for(5_000_000, Decimal(rate)), foreign=foreign
                )
                swapped = True
            out.append(row)
        card_rows.append(tuple(out))
    model = replace(model, card_rows=tuple(card_rows))

    lines = render_lines(model)
    assert f"Wisselkoers JPY {text}" in lines
    assert parse_statement(lines) == expected_statement(model)
