"""Writes the app's OpenAPI document to `openapi.json`, the contract the frontend generates from.

    uv run python scripts/export_openapi.py            # regenerate openapi.json
    uv run python scripts/export_openapi.py --check    # exit 1 when the file is stale
    uv run python scripts/export_openapi.py --output PATH

The file is committed; `tests/test_openapi_snapshot.py` fails when it is stale."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.main import app  # noqa: E402


def render() -> str:
    """The document as stable, diff-friendly JSON."""
    return json.dumps(app.openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Writes the document, or with `--check` compares it with the file on disk."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--output", type=Path, default=ROOT / "openapi.json")
    parser.add_argument("--check", action="store_true", help="fail if the file is out of date")
    args = parser.parse_args(argv)
    document = render()
    if args.check:
        if args.output.exists() and args.output.read_text() == document:
            return 0
        print(
            f"{args.output} is stale: run `uv run python scripts/export_openapi.py`",
            file=sys.stderr,
        )
        return 1
    args.output.write_text(document)
    return 0


if __name__ == "__main__":
    sys.exit(main())
