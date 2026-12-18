"""The committed `openapi.json` matches the app, and a stale copy fails the test."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "export_openapi.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    """The export script in a fresh process, so no test's probe routes are in the app."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_committed_openapi_json_is_current() -> None:
    result = _run("--check")

    assert result.returncode == 0, "openapi.json is stale: run scripts/export_openapi.py"


def test_a_hand_edit_makes_the_check_fail_and_regenerating_fixes_it(tmp_path: Path) -> None:
    copy = tmp_path / "openapi.json"

    assert _run("--output", str(copy)).returncode == 0
    assert _run("--check", "--output", str(copy)).returncode == 0

    copy.write_text(copy.read_text().replace('"Home Budgeter"', '"Hand Edited"'))
    assert _run("--check", "--output", str(copy)).returncode == 1

    assert _run("--output", str(copy)).returncode == 0
    assert _run("--check", "--output", str(copy)).returncode == 0


def test_a_missing_file_is_stale(tmp_path: Path) -> None:
    assert _run("--check", "--output", str(tmp_path / "absent.json")).returncode == 1
