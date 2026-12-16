"""Opaque keyset cursors for the list endpoints.

A cursor is unpadded base64url JSON `{"v": 1, "l": <list>, "k": <keyset>, "f": <filter hash>}`.
Clients treat it as opaque. Decoding is strict and lives in one function: every way a cursor
can be wrong is the same `invalid_cursor` 422."""

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from app.errors import ApiError, ErrorCode, issue
from app.schemas import MAX_ID

CURSOR_VERSION = 1
MAX_CURSOR_LENGTH = 512
DEFAULT_LIMIT = 100
MAX_LIMIT = 1000

CURSOR_DESCRIPTION = (
    "An opaque cursor: pass the `next_cursor` of the previous page, with the same filters. "
    "`limit` may change between pages. A walk reaches every matching row exactly once only "
    "while the data does not change: a row inserted during the walk, or edited across the sort "
    "key or a filter, can be missed or repeated."
)

TRANSACTIONS = "transactions"
IMPORT_JOBS = "import-jobs"
TRANSFER_MATCHES = "transfer-matches"

# What each list's keyset holds, in order: `date` is an ISO date, `id` a row id.
KEYSET_SHAPES: Mapping[str, tuple[str, ...]] = {
    TRANSACTIONS: ("date", "id"),
    IMPORT_JOBS: ("id",),
    TRANSFER_MATCHES: ("id",),
}

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_BASE64URL = re.compile(r"[A-Za-z0-9_-]*")

Keyset = tuple[Any, ...]


def filter_hash(filters: Mapping[str, object]) -> str:
    """A short hash of the normalized filters; `limit` is not one of them."""
    normalized = json.dumps(
        {name: _normal(value) for name, value in filters.items()}, sort_keys=True
    )
    return hashlib.sha256(normalized.encode()).hexdigest()[:16]


def _normal(value: object) -> object:
    return value.isoformat() if isinstance(value, date) else value


def encode_cursor(list_name: str, keyset: Keyset, filters: Mapping[str, object]) -> str:
    """The cursor that continues `list_name` after the row with this keyset."""
    payload = {
        "v": CURSOR_VERSION,
        "l": list_name,
        "k": [_normal(part) for part in keyset],
        "f": filter_hash(filters),
    }
    text = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def invalid_cursor() -> ApiError:
    """The one answer to every cursor that is not one this list handed out for these filters."""
    message = "The cursor is not valid for this list and these filters; start again without it."
    return ApiError(
        422,
        ErrorCode.INVALID_CURSOR,
        message,
        [issue(["query", "cursor"], message, "invalid_cursor")],
    )


def decode_cursor(raw: str, list_name: str, filters: Mapping[str, object]) -> Keyset:
    """The keyset a cursor holds, or `invalid_cursor` for anything that is not exactly one.

    Refused: a length over 512, bad base64 or JSON, wrong or extra keys, a version other than
    1, another list's cursor, a bad date, an id outside `1..MAX_ID`, and a cursor made for
    other filters."""
    if len(raw) > MAX_CURSOR_LENGTH or not _BASE64URL.fullmatch(raw):
        raise invalid_cursor()
    try:
        padded = raw + "=" * (-len(raw) % 4)
        payload: Any = json.loads(base64.b64decode(padded, altchars=b"-_", validate=True))
    except (binascii.Error, ValueError):
        raise invalid_cursor() from None
    if not isinstance(payload, dict) or set(payload) != {"v", "l", "k", "f"}:
        raise invalid_cursor()
    version = payload["v"]
    if type(version) is not int or version != CURSOR_VERSION:
        raise invalid_cursor()
    if payload["l"] != list_name or payload["f"] != filter_hash(filters):
        raise invalid_cursor()
    return _keyset(payload["k"], KEYSET_SHAPES[list_name])


def _keyset(raw: object, shape: Sequence[str]) -> Keyset:
    if not isinstance(raw, list) or len(raw) != len(shape):
        raise invalid_cursor()
    parts: list[Any] = []
    for part, kind in zip(raw, shape, strict=True):
        if kind == "id":
            if type(part) is not int or not 1 <= part <= MAX_ID:
                raise invalid_cursor()
            parts.append(part)
        else:
            if not isinstance(part, str) or not _DATE.fullmatch(part):
                raise invalid_cursor()
            try:
                parts.append(date.fromisoformat(part))
            except ValueError:
                raise invalid_cursor() from None
    return tuple(parts)
