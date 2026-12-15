"""Smoke test before any parser exists: rendered lines survive a PDF and extraction."""

import re

import pytest

from app.ics import extract_lines
from app.ics_synth import Shape, Variant, make_model, model_for_seed, render_lines
from tests.pdf_helpers import statement_pdf


def _spaced(lines: list[str]) -> list[str]:
    return [re.sub(r"\s+", " ", line).strip() for line in lines]


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("variant", list(Variant))
def test_extracted_lines_equal_the_rendered_lines(seed: int, variant: Variant) -> None:
    lines = render_lines(model_for_seed(seed), variant)
    assert _spaced(extract_lines(statement_pdf(lines))) == _spaced(lines)


@pytest.mark.parametrize("seed", range(4))
def test_a_two_page_statement_survives(seed: int) -> None:
    lines = render_lines(make_model(seed, Shape.TWO_PAGE))
    assert _spaced(extract_lines(statement_pdf(lines))) == _spaced(lines)
