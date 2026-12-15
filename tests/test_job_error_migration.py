"""The migration that rewrites stored job errors from `{status, detail}` to the envelope."""

import asyncio
import json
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
CONFLICT = {
    "message": "The file disagrees with stored rows where they overlap.",
    "conflicts": [
        {"booked_on": "2026-08-08", "expected_before_cents": 1, "actual_before_cents": 2}
    ],
}
OLD_ERRORS: dict[str, dict[str, Any]] = {
    "bad_request": {"status": 400, "detail": "File is neither UTF-8 nor cp1252"},
    "unprocessable": {"status": 422, "detail": "line 2, amount: not a number"},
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

    assert upgraded["bad_request"] == {
        "status": 400,
        "code": "bad_request",
        "message": "File is neither UTF-8 nor cp1252",
        "details": None,
    }
    assert upgraded["unprocessable"]["code"] == "invalid_request"
    assert upgraded["unprocessable"]["message"] == "line 2, amount: not a number"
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

    assert downgraded["bad_request"] == OLD_ERRORS["bad_request"]
    assert downgraded["unprocessable"] == OLD_ERRORS["unprocessable"]
    assert downgraded["conflict"] == OLD_ERRORS["conflict"]
    assert downgraded["internal"] == {"status": 500, "detail": INTERNAL_MESSAGE}
