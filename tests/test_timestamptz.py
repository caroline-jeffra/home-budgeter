"""Every datetime column is `timestamptz`, and every instant survives the migration."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from httpx import AsyncClient
from pytest_asyncio import fixture
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alembic import command
from app.config import settings
from app.db import engine
from tests.factories import make_import_job
from tests.time_helpers import utc

AUTH = {"Authorization": f"Bearer {settings.api_token}"}
BEFORE = "f2a8c4e6b1d3"
NEW_YORK_NOON = datetime(2026, 12, 10, 17, 0, tzinfo=UTC)
"""2026-12-10 12:00 in America/New_York, as an instant."""
ROOT = Path(__file__).resolve().parent.parent


async def _move(revision: str, *, up: bool) -> None:
    step = command.upgrade if up else command.downgrade
    await asyncio.to_thread(step, Config("alembic.ini"), revision)


async def _sql(statement: str, **params: Any) -> list[Any]:
    async with engine.begin() as connection:
        result = await connection.execute(text(statement), params)
        return list(result.all()) if result.returns_rows else []


@fixture
async def before_timestamptz(_schema: None) -> AsyncGenerator[None]:
    """The schema one revision before the migration, empty; head is restored afterwards."""
    await _move(BEFORE, up=False)
    try:
        yield
    finally:
        await _sql("TRUNCATE accounts CASCADE")
        await _move(BEFORE, up=False)
        await _move("head", up=True)


async def _all_datetime_columns() -> list[tuple[str, str, str]]:
    rows = await _sql(
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' AND data_type LIKE 'timestamp%' "
        "ORDER BY table_name, column_name"
    )
    return [tuple(row) for row in rows]


async def test_every_datetime_column_is_timestamptz(_schema: None) -> None:
    columns = await _all_datetime_columns()

    assert len(columns) == 16
    assert {data_type for _, _, data_type in columns} == {"timestamp with time zone"}


async def test_a_response_timestamp_is_utc_aware(
    client: AsyncClient, session: AsyncSession
) -> None:
    job = await make_import_job(session)
    job_id = job.id

    body = (await client.get(f"/import-jobs/{job_id}", headers=AUTH)).json()

    created = utc(body["created_at"])
    assert created is not None
    assert abs((datetime.now(UTC) - created).total_seconds()) < 3600


async def test_autogenerate_shows_no_diff_and_there_is_one_head(_schema: None) -> None:
    config = Config("alembic.ini")

    await asyncio.to_thread(command.check, config)

    assert len(ScriptDirectory.from_config(config).get_heads()) == 1


def test_no_compose_or_deploy_file_sets_pgtz() -> None:
    files = [
        *ROOT.glob("docker-compose*.yml"),
        ROOT / "Dockerfile",
        ROOT / "Caddyfile",
        ROOT / "Makefile",
        ROOT / ".env.example",
        ROOT / ".env.test.example",
        *(ROOT / ".github").rglob("*.yml"),
    ]

    assert [f.name for f in files if "PGTZ" in f.read_text()] == []


async def test_the_migration_round_trips_every_instant_under_pgtz(
    before_timestamptz: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PGTZ", "America/New_York")
    account = (
        await _sql(
            "INSERT INTO accounts (name, bank_name, created_at, updated_at) "
            "VALUES ('a', 'abn_amro', '2026-12-10 12:00:00', '2026-12-10 12:00:00') RETURNING id"
        )
    )[0][0]
    await _sql(
        "INSERT INTO import_jobs (account_id, filename, size, file_sha256, status, raw_bytes, "
        "claimed_at, run_after, created_at) VALUES (:a, 'f.csv', 1, 'x', 'running', '\\x00', "
        "'2026-12-10 12:00:00', '2026-12-10 12:00:00', '2026-12-10 12:00:00')",
        a=account,
    )
    query = "SELECT claimed_at, run_after, created_at FROM import_jobs"

    await _move("head", up=True)
    after_upgrade = (await _sql(query))[0]
    await _move(BEFORE, up=False)
    after_downgrade = (await _sql("SELECT claimed_at::text FROM import_jobs"))[0][0]
    await _move("head", up=True)
    after_round_trip = (await _sql(query))[0]

    assert tuple(after_upgrade) == (NEW_YORK_NOON,) * 3
    assert after_downgrade == "2026-12-10 12:00:00"
    assert tuple(after_round_trip) == (NEW_YORK_NOON,) * 3
    created = (await _sql("SELECT created_at, updated_at FROM accounts"))[0]
    assert tuple(created) == (NEW_YORK_NOON,) * 2
