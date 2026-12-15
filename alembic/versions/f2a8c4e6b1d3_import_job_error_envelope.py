"""import job errors in the error envelope's shape

Revision ID: f2a8c4e6b1d3
Revises: d6f1a4b9c3e8
Create Date: 2026-12-15 09:00:00.000000

"""

import json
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


def _rewrite(error: dict[str, Any]) -> dict[str, Any]:
    """`{status, detail}` as `{status, code, message, details}`; a stored 5xx loses its text.

    The old text of a 5xx was an exception's message and could hold rows of the file."""
    status = int(error["status"])
    detail = error["detail"]
    if status >= 500:
        return {
            "status": status,
            "code": _generic_code(status),
            "message": INTERNAL_MESSAGE,
            "details": None,
        }
    if isinstance(detail, str):
        return {"status": status, "code": _generic_code(status), "message": detail, "details": None}
    return {
        "status": status,
        "code": "balance_conflict",
        "message": detail["message"],
        "details": {"conflicts": detail["conflicts"]},
    }


def _restore(error: dict[str, Any]) -> dict[str, Any]:
    """The envelope as the old `{status, detail}`; a stored 5xx keeps its fixed text."""
    details = error["details"]
    if error["code"] == "balance_conflict" and details is not None:
        detail: Any = {"message": error["message"], "conflicts": details["conflicts"]}
    else:
        detail = error["message"]
    return {"status": error["status"], "detail": detail}


def _convert(rewrite: Any) -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT id, error FROM import_jobs WHERE error IS NOT NULL ORDER BY id")
    ).all()
    for job_id, error in rows:
        bind.execute(
            sa.text("UPDATE import_jobs SET error = CAST(:error AS jsonb) WHERE id = :id"),
            {"error": json.dumps(rewrite(error)), "id": job_id},
        )


def upgrade() -> None:
    """Rewrite every stored job error from `{status, detail}` to the envelope's fields."""
    _convert(_rewrite)


def downgrade() -> None:
    """Rewrite every stored job error back to `{status, detail}`; a 5xx keeps its fixed text."""
    _convert(_restore)
