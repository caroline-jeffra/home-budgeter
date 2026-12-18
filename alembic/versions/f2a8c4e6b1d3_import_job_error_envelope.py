"""import job errors in the error envelope's shape

The upgrade rewrites every stored `{status, detail}` as `{status, code, message, details}`.
The importer's own fixed messages map to their specific code and today's status. Every other
stored message, of any status, is replaced by the fixed message of its code, because the old
text of a 4xx could hold a row of the file; only the balance conflict keeps its message and
its conflict list. Rows already in the new shape, and a jsonb null, are left alone.

The downgrade is lossy: it restores the `{status, detail}` shape only. A message replaced by
the upgrade is not recovered, and a specific code's status is today's, not the old one.

Revision ID: f2a8c4e6b1d3
Revises: d6f1a4b9c3e8
Create Date: 2026-12-15 09:00:00.000000

"""

import json
import re
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f2a8c4e6b1d3"
down_revision: str | Sequence[str] | None = "d6f1a4b9c3e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen copies: a migration must not follow the application's constants.
INTERNAL_MESSAGE = "Something went wrong on our side."
GENERIC_CODES = {
    400: "bad_request",
    401: "unauthorized",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    422: "invalid_request",
    500: "internal",
}


def _generic_code(status: int) -> str:
    code = GENERIC_CODES.get(status)
    if code is not None:
        return code
    return "internal" if status >= 500 else "bad_request"


# Fixed message of each generic code, for a stored message that is not the importer's own.
FIXED_MESSAGES = {
    "bad_request": "The request is malformed.",
    "unauthorized": "Invalid or missing token",
    "not_found": "The entity does not exist.",
    "method_not_allowed": "Method Not Allowed",
    "conflict": "The request clashes with stored state.",
    "payload_too_large": "The upload is too large.",
    "invalid_request": "The request is not valid.",
    "internal": INTERNAL_MESSAGE,
}

# The importer's own legacy messages: (stored text pattern, code, today's status). The text
# holds no value of the file: it names a batch, a bank or an encoding profile only.
KNOWN_MESSAGES = (
    (re.compile(r"File has no transactions"), "csv_empty", 422),
    (re.compile(r"File is neither UTF-8 nor .*", re.DOTALL), "csv_encoding", 422),
    (
        re.compile(r"this file was imported as batch \d+ and voided: .*", re.DOTALL),
        "file_voided",
        409,
    ),
    (re.compile(r"This file is already being imported\."), "import_busy", 409),
    (
        re.compile(r"Another import for this account is in progress; retry when it finishes\."),
        "import_busy",
        409,
    ),
    (
        re.compile(
            r"A row in this file collided with a transaction written during the import\..*",
            re.DOTALL,
        ),
        "import_changed",
        409,
    ),
    (
        re.compile(r"[a-z_]+ accounts have no CSV import; they import from statements"),
        "csv_unsupported_account",
        422,
    ),
)


def _rewrite(error: dict[str, Any]) -> dict[str, Any]:
    """`{status, detail}` as `{status, code, message, details}`, with no file text kept.

    The old text of a 4xx or 5xx could hold rows of the file, so only the importer's own
    messages and the balance conflict keep theirs."""
    status = int(error["status"])
    detail = error["detail"]
    if status < 500 and isinstance(detail, dict):
        return {
            "status": status,
            "code": "balance_conflict",
            "message": detail["message"],
            "details": {"conflicts": detail["conflicts"]},
        }
    if status < 500 and isinstance(detail, str):
        for pattern, code, today in KNOWN_MESSAGES:
            if pattern.fullmatch(detail):
                return {"status": today, "code": code, "message": detail, "details": None}
    code = _generic_code(status)
    return {"status": status, "code": code, "message": FIXED_MESSAGES[code], "details": None}


def _is_legacy(error: Any) -> bool:
    """True for a stored `{status, detail}`; a null, or a row already in the new shape, is not."""
    return (
        isinstance(error, dict) and "detail" in error and "status" in error and "code" not in error
    )


def _is_current(error: Any) -> bool:
    """True for a stored envelope; a null, or a row already in the old shape, is not."""
    return isinstance(error, dict) and "code" in error and "details" in error


def _restore(error: dict[str, Any]) -> dict[str, Any]:
    """The envelope as the old `{status, detail}`; a stored 5xx keeps its fixed text."""
    details = error["details"]
    if error["code"] == "balance_conflict" and details is not None:
        detail: Any = {"message": error["message"], "conflicts": details["conflicts"]}
    else:
        detail = error["message"]
    return {"status": error["status"], "detail": detail}


def _convert(rewrite: Any, selects: Any) -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT id, error FROM import_jobs WHERE error IS NOT NULL ORDER BY id")
    ).all()
    for job_id, error in rows:
        if not selects(error):
            continue
        bind.execute(
            sa.text("UPDATE import_jobs SET error = CAST(:error AS jsonb) WHERE id = :id"),
            {"error": json.dumps(rewrite(error)), "id": job_id},
        )


def upgrade() -> None:
    """Rewrite every stored job error from `{status, detail}` to the envelope's fields."""
    _convert(_rewrite, _is_legacy)


def downgrade() -> None:
    """Rewrite every stored envelope back to `{status, detail}`; lossy, see the module docstring."""
    _convert(_restore, _is_current)
