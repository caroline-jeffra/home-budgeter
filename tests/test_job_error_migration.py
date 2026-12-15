"""The migration that rewrites stored job errors from `{status, detail}` to the envelope."""

import asyncio
import json
import re
from collections.abc import AsyncGenerator
from typing import Any

from alembic.config import Config
from pytest_asyncio import fixture
from sqlalchemy import text

from alembic import command
from app.db import engine
from app.errors import INTERNAL_MESSAGE
from app.schemas import ImportJobRead

BEFORE = "d6f1a4b9c3e8"
FIXED = {"bad_request": "The request is malformed.", "invalid_request": "The request is not valid."}
CONFLICT = {
    "message": "The file disagrees with stored rows where they overlap.",
    "conflicts": [
        {"booked_on": "2026-08-08", "expected_before_cents": 1, "actual_before_cents": 2}
    ],
}
OLD_ERRORS: dict[str, dict[str, Any]] = {
    "bad_request": {"status": 400, "detail": "row 12345 is malformed"},
    "unprocessable": {
        "status": 422,
        "detail": "line 2: startsaldo 19715 + amount -655 != endsaldo 19061",
    },
    "empty": {"status": 400, "detail": "File has no transactions"},
    "encoding": {"status": 400, "detail": "File is neither UTF-8 nor cp1252"},
    "voided": {
        "status": 409,
        "detail": "this file was imported as batch 7 and voided: wrong file; upload a fresh export",
    },
    "busy": {"status": 409, "detail": "This file is already being imported."},
    "account_busy": {
        "status": 409,
        "detail": "Another import for this account is in progress; retry when it finishes.",
    },
    "changed": {
        "status": 409,
        "detail": "A row in this file collided with a transaction written during the "
        "import. Nothing was imported; retry the upload.",
    },
    "unsupported": {
        "status": 422,
        "detail": "ics accounts have no CSV import; they import from statements",
    },
    "other_conflict": {"status": 409, "detail": "something with 99999 in it"},
    "internal": {"status": 500, "detail": "ProgrammingError: invalid input value 'ALBERT HEIJN'"},
    "conflict": {"status": 409, "detail": CONFLICT},
}


async def _move(revision: str, *, up: bool) -> None:
    step = command.upgrade if up else command.downgrade
    await asyncio.to_thread(step, Config("alembic.ini"), revision)


async def _sql(statement: str, **params: Any) -> list[Any]:
    async with engine.begin() as connection:
        result = await connection.execute(text(statement), params)
        return list(result.all()) if result.returns_rows else []


@fixture
async def before_envelope(_schema: None) -> AsyncGenerator[None]:
    """The schema one revision before the migration, empty; head is restored afterwards."""
    await _move(BEFORE, up=False)
    try:
        yield
    finally:
        await _sql("TRUNCATE accounts CASCADE")
        await _move(BEFORE, up=False)
        await _move("head", up=True)


async def _seed() -> dict[str, int]:
    account = (
        await _sql("INSERT INTO accounts (name, bank_name) VALUES ('a', 'abn_amro') RETURNING id")
    )[0][0]
    ids = {}
    for index, (name, error) in enumerate(OLD_ERRORS.items()):
        ids[name] = (
            await _sql(
                "INSERT INTO import_jobs (account_id, filename, size, file_sha256, status, "
                "finished_at, error) VALUES (:a, 'f.csv', 1, :sha, 'failed', now(), "
                "CAST(:error AS jsonb)) RETURNING id",
                a=account,
                sha=f"{index:064d}",
                error=json.dumps(error),
            )
        )[0][0]
    return ids


async def _errors(ids: dict[str, int]) -> dict[str, dict[str, Any]]:
    rows = await _sql("SELECT id, error FROM import_jobs")
    by_id = {row.id: row.error for row in rows}
    return {name: by_id[job_id] for name, job_id in ids.items()}


def _read(job_id: int, error: dict[str, Any]) -> ImportJobRead:
    """The stored error as the API reads it."""
    return ImportJobRead.model_validate(
        {
            "id": job_id,
            "account_id": 1,
            "filename": "f.csv",
            "size": 1,
            "status": "failed",
            "attempts": 1,
            "failures": 0,
            "created_at": "2026-12-10T12:00:00+00:00",
            "claimed_at": None,
            "finished_at": None,
            "import_batch_id": None,
            "result": None,
            "error": error,
        }
    )


async def test_stored_job_errors_are_rewritten_and_the_downgrade_restores_them(
    before_envelope: None,
) -> None:
    ids = await _seed()

    await _move("head", up=True)
    upgraded = await _errors(ids)

    assert upgraded["bad_request"]["code"] == "bad_request"
    assert upgraded["bad_request"]["message"] == FIXED["bad_request"]
    assert upgraded["unprocessable"] == {
        "status": 422,
        "code": "invalid_request",
        "message": FIXED["invalid_request"],
        "details": None,
    }
    assert upgraded["other_conflict"]["code"] == "conflict"
    assert "99999" not in json.dumps(upgraded["other_conflict"])
    assert upgraded["empty"] == {
        "status": 422,
        "code": "csv_empty",
        "message": "File has no transactions",
        "details": None,
    }
    for name, code in {
        "encoding": "csv_encoding",
        "voided": "file_voided",
        "busy": "import_busy",
        "account_busy": "import_busy",
        "changed": "import_changed",
        "unsupported": "csv_unsupported_account",
    }.items():
        assert upgraded[name]["code"] == code
        assert upgraded[name]["message"] == OLD_ERRORS[name]["detail"]
        assert upgraded[name]["details"] is None
    assert not re.search(r"\d", upgraded["unprocessable"]["message"])
    assert "12345" not in json.dumps(upgraded["bad_request"])
    assert upgraded["internal"] == {
        "status": 500,
        "code": "internal",
        "message": INTERNAL_MESSAGE,
        "details": None,
    }
    assert "HEIJN" not in json.dumps(upgraded)
    assert upgraded["conflict"] == {
        "status": 409,
        "code": "balance_conflict",
        "message": CONFLICT["message"],
        "details": {"conflicts": CONFLICT["conflicts"]},
    }
    for name, job_id in ids.items():
        assert _read(job_id, upgraded[name]).error is not None

    await _move(BEFORE, up=False)
    downgraded = await _errors(ids)

    assert downgraded["bad_request"] == {"status": 400, "detail": FIXED["bad_request"]}
    assert downgraded["conflict"] == OLD_ERRORS["conflict"]
    assert downgraded["internal"] == {"status": 500, "detail": INTERNAL_MESSAGE}


async def test_the_upgrade_skips_a_json_null_and_a_row_already_in_the_new_shape(
    before_envelope: None,
) -> None:
    ids = await _seed()
    account = (await _sql("SELECT id FROM accounts"))[0][0]
    current = {"status": 422, "code": "csv_format", "message": "line 2, amount", "details": None}
    for index, error in enumerate(("null", json.dumps(current)), start=50):
        await _sql(
            "INSERT INTO import_jobs (account_id, filename, size, file_sha256, status, "
            "finished_at, error) VALUES (:a, 'f.csv', 1, :sha, 'failed', now(), "
            "CAST(:error AS jsonb))",
            a=account,
            sha=f"{index:064d}",
            error=error,
        )

    await _move("head", up=True)

    rows = await _sql("SELECT error FROM import_jobs WHERE id <> ALL(:ids)", ids=list(ids.values()))
    stored = [row.error for row in rows]
    assert len(stored) == 2
    assert current in stored
    assert None in stored
