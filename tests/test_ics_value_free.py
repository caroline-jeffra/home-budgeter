"""An error from the parser holds a check name and a line number, and nothing of the statement."""

import copy
import pickle
import traceback
from collections.abc import Callable, Sequence

import pytest

import app.ics
from app.ics import StatementFormatError, extract_lines, parse_statement
from app.ics_synth import (
    MUTATORS,
    Shape,
    StatementModel,
    format_euros,
    format_rate,
    make_model,
    render_lines,
)


def _secrets(model: StatementModel) -> set[str]:
    """Every description and every amount, as written, that must never leave in an error."""
    found: set[str] = set()
    for row in model.rows:
        found.add(row.description)
        found.add(format_euros(row.amount_cents))
        if row.foreign is not None:
            found.add(format_euros(row.foreign.amount_cents))
            found.add(format_rate(row.foreign.rate))
    found.add(format_euros(model.previous_balance_cents))
    found.add(format_euros(model.new_balance_cents))
    found.add(format_euros(model.payments_cents))
    found.add(format_euros(model.spending_cents))
    found.discard("0,00")
    return found


def _outputs(error: BaseException) -> list[str]:
    return [str(error), repr(error), "".join(traceback.format_exception(error))]


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize(
    ("mutate", "check"), MUTATORS, ids=[f"{m.__name__}-{c.value}" for m, c in MUTATORS]
)
def test_no_check_error_holds_statement_text_or_amounts(
    mutate: Callable[[Sequence[str]], list[str]], check: object, seed: int
) -> None:
    model = make_model(seed, Shape.TWO_PAGE)
    with pytest.raises(StatementFormatError) as raised:
        parse_statement(mutate(render_lines(model)))
    assert raised.value.__context__ is None and raised.value.__cause__ is None
    for output in _outputs(raised.value):
        for secret in _secrets(model):
            assert secret not in output


def test_a_check_error_names_only_its_check_and_line() -> None:
    error = StatementFormatError(app.ics.Check.DATES, 12)
    assert str(error) == "dates at line 12"
    assert repr(error) == "StatementFormatError('dates', 12)"
    assert error.args == ("dates", 12)


def test_a_wrapped_error_keeps_the_original_out_of_the_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(euros: str) -> int:
        raise ValueError(f"cannot read {euros} for Bol.com Utrecht")

    monkeypatch.setattr(app.ics, "_cents", explode)
    with pytest.raises(StatementFormatError) as raised:
        parse_statement(render_lines(make_model(1, Shape.TWO_PAGE)))
    assert raised.value.check is app.ics.Check.UNREADABLE
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    for output in _outputs(raised.value):
        assert "Bol.com" not in output
        assert "cannot read" not in output


def test_a_corrupt_pdf_error_holds_no_original_exception() -> None:
    with pytest.raises(StatementFormatError) as raised:
        extract_lines(b"%PDF-1.7\ngarbage")
    assert raised.value.__context__ is None and raised.value.__cause__ is None


@pytest.mark.parametrize("line_no", [None, 12])
def test_an_error_survives_pickle_and_copy(line_no: int | None) -> None:
    error = StatementFormatError(app.ics.Check.DATES, line_no)
    for twin in (pickle.loads(pickle.dumps(error)), copy.copy(error), copy.deepcopy(error)):
        assert isinstance(twin, StatementFormatError)
        assert isinstance(twin.check, app.ics.Check)
        assert twin.check is error.check
        assert twin.line_no == line_no
        assert str(twin) == str(error)
        assert repr(twin) == repr(error)
