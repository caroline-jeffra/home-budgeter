"""Tests for the real-statement check script, run on generated PDFs."""

from pathlib import Path

import pytest

from app.ics_synth import Shape, bad_rate, make_model, render_lines
from scripts.check_ics_parser import main
from tests.pdf_helpers import statement_pdf


def _write(folder: Path, name: str, lines: list[str]) -> None:
    (folder / name).write_bytes(statement_pdf(lines))


def test_it_reports_each_statement_without_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    models = [make_model(1, Shape.TWO_PAGE), make_model(2, Shape.STANDARD)]
    _write(tmp_path, "a-first.pdf", render_lines(models[0]))
    _write(tmp_path, "b-second.pdf", render_lines(models[1]))
    _write(tmp_path, "c-broken.pdf", bad_rate(render_lines(models[0])))
    (tmp_path / "d-corrupt.pdf").write_bytes(b"not a pdf")

    status = main([str(tmp_path)])

    out = capsys.readouterr().out
    assert status == 1
    lines = out.splitlines()
    assert lines[0].startswith("pypdfium2 ")
    assert lines[1].startswith("Statement 1: rows=") and lines[1].endswith("PASS")
    assert lines[2].startswith("Statement 2: rows=") and lines[2].endswith("PASS")
    assert lines[3].startswith("Statement 3: FAIL fx_rate line ")
    assert lines[4] == "Statement 4: FAIL unreadable"
    assert lines[5] == "2 of 4 passed"
    for model in models:
        for row in model.rows:
            assert row.description not in out
    for name in ("a-first", "b-second", "c-broken", "d-corrupt"):
        assert name not in out


def test_every_clean_statement_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, "one.pdf", render_lines(make_model(3, Shape.TWO_PAGE)))
    assert main([str(tmp_path)]) == 0
    assert "1 of 1 passed" in capsys.readouterr().out


def test_an_unexpected_exception_prints_its_type_name_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(pdf: bytes) -> list[str]:
        raise KeyError("secret Bol.com 12,34")

    _write(tmp_path, "one.pdf", render_lines(make_model(3, Shape.TWO_PAGE)))
    monkeypatch.setattr("scripts.check_ics_parser.extract_lines", explode)

    assert main([str(tmp_path)]) == 1

    out = capsys.readouterr().out
    assert "Statement 1: ERROR KeyError" in out
    assert "secret" not in out
    assert "12,34" not in out


def test_a_folder_without_pdfs_is_a_usage_error(tmp_path: Path) -> None:
    assert main([str(tmp_path)]) == 2
    assert main([]) == 2
