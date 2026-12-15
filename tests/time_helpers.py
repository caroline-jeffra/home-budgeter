"""Reading the timestamps the API sends."""

from datetime import UTC, datetime

ARCHIVED = datetime(2026, 5, 1, 9, 30, tzinfo=UTC)
"""The instant the category tests archive a category at."""


def utc(value: str | None) -> datetime | None:
    """A response timestamp parsed, failing unless it is offset-aware UTC."""
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    assert parsed.utcoffset() is not None, f"{value!r} has no offset"
    assert parsed.utcoffset().total_seconds() == 0, f"{value!r} is not UTC"  # type: ignore[union-attr]
    return parsed
