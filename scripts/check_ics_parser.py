"""Run the app's ICS statement parser on a folder of real PDFs without leaking their contents.

Usage (in your own terminal, NOT through Claude Code's `!` prefix), from the repo root:

    uv run python -m scripts.check_ics_parser <private-folder>

Reads every *.pdf in <private-folder>, in file name order, and prints a value-free report:
the pypdfium2 version, then per numbered statement its row and card counts and PASS, or the
failing check and line number. Any other failure prints as its exception type name only.
No amounts, names, merchants, card digits, dates or file names appear in the report.
Exit status is 0 when every statement passes, 1 when any fails, 2 on a usage error.
"""

import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path

from app.ics import StatementFormatError, extract_lines, parse_statement


def _check(pdf: Path) -> tuple[bool, str]:
    """Whether one statement passes, and its value-free report line."""
    try:
        statement = parse_statement(extract_lines(pdf.read_bytes()))
    except StatementFormatError as error:
        where = "" if error.line_no is None else f" line {error.line_no}"
        return False, f"FAIL {error.check.value}{where}"
    except Exception as error:  # noqa: BLE001 - report any failure, by type name only
        return False, f"ERROR {type(error).__name__}"
    return True, f"rows={len(statement.rows)} cards={len(statement.cards)} PASS"


def main(argv: Sequence[str]) -> int:
    """Check every PDF in the folder named by `argv[0]`; return the process exit status."""
    if len(argv) != 1:
        print(__doc__)
        return 2
    folder = Path(argv[0]).expanduser()
    pdfs = sorted(folder.glob("*.pdf")) if folder.is_dir() else []
    if not pdfs:
        print("No PDFs found in the folder.")
        return 2
    print(f"pypdfium2 {version('pypdfium2')}")
    passed = 0
    for number, pdf in enumerate(pdfs, 1):
        ok, report = _check(pdf)
        passed += ok
        print(f"Statement {number}: {report}")
    print(f"{passed} of {len(pdfs)} passed")
    return 0 if passed == len(pdfs) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
