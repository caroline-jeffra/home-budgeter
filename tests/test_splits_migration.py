"""Tests for the migration that gives every transaction a split matching its row."""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from alembic.config import Config
from pytest_asyncio import fixture
from sqlalchemy import text

from alembic import command
from app.db import engine

BEFORE = "6e2b8f4a1c93"
SPLITS = "b4d9e2f7a1c6"


async def _move(revision: str, *, up: bool) -> None:
    config = Config("alembic.ini")
    step = command.upgrade if up else command.downgrade
    await asyncio.to_thread(step, config, revision)


async def _sql(statement: str, **params: Any) -> list[Any]:
    async with engine.begin() as connection:
        result = await connection.execute(text(statement), params)
        return list(result.all()) if result.returns_rows else []


@fixture
async def before_splits(_schema: None) -> AsyncGenerator[None]:
    """The schema one revision before the migration, empty; head is restored afterwards."""
    await _move(BEFORE, up=False)
    try:
        yield
    finally:
        await _sql("TRUNCATE accounts, categories CASCADE")
        await _move(BEFORE, up=False)
        await _move("head", up=True)


async def _seed_account_and_categories() -> tuple[int, int, int]:
    account = (
        await _sql("INSERT INTO accounts (name, bank_name) VALUES ('a', 'abn_amro') RETURNING id")
    )[0][0]
    first = (
        await _sql(
            "INSERT INTO categories (name, is_recurring) VALUES ('first', false) RETURNING id"
        )
    )[0][0]
    second = (
        await _sql(
            "INSERT INTO categories (name, is_recurring) VALUES ('second', false) RETURNING id"
        )
    )[0][0]
    return account, first, second


async def _row(account: int, amount: int, category: int | None, line: int) -> int:
    rows = await _sql(
        "INSERT INTO transactions (account_id, booked_on, transacted_on, amount_cents, "
        "category_id, description, raw_description, normalizer_version, line_no) "
        "VALUES (:a, '2026-01-15', '2026-01-15', :amount, :c, 'd', 'd', 1, :line) RETURNING id",
        a=account,
        amount=amount,
        c=category,
        line=line,
    )
    return int(rows[0][0])


async def _split(row: int, amount: int, category: int | None) -> None:
    await _sql(
        "INSERT INTO transaction_splits (transaction_id, category_id, amount_cents) "
        "VALUES (:t, :c, :amount)",
        t=row,
        c=category,
        amount=amount,
    )


async def _splits_of(row: int) -> list[tuple[int, int | None]]:
    rows = await _sql(
        "SELECT amount_cents, category_id FROM transaction_splits "
        "WHERE transaction_id = :t ORDER BY id",
        t=row,
    )
    return [(r[0], r[1]) for r in rows]


async def test_the_migration_repairs_and_backfills(before_splits: None) -> None:
    account, first, second = await _seed_account_and_categories()
    wrong = await _row(account, -1_000, first, 1)
    await _split(wrong, -900, second)
    missing = await _row(account, -500, second, 2)
    divided = await _row(account, -700, None, 3)
    await _split(divided, -200, first)
    await _split(divided, -500, None)

    await _move(SPLITS, up=True)

    assert await _splits_of(wrong) == [(-1_000, first)]
    assert await _splits_of(missing) == [(-500, second)]
    assert await _splits_of(divided) == [(-200, first), (-500, None)]


async def test_the_migration_fails_naming_rows_whose_splits_do_not_sum(
    before_splits: None,
) -> None:
    account, first, _ = await _seed_account_and_categories()
    bad = await _row(account, -700, None, 1)
    await _split(bad, -200, first)
    await _split(bad, -400, None)

    with pytest.raises(RuntimeError, match=f"{bad}"):
        await _move(SPLITS, up=True)


async def test_the_downgrade_is_refused_while_a_row_has_two_splits(before_splits: None) -> None:
    await _move(SPLITS, up=True)
    account, first, _ = await _seed_account_and_categories()
    divided = await _row(account, -700, None, 1)
    await _split(divided, -200, first)
    await _split(divided, -500, None)

    with pytest.raises(RuntimeError, match=f"{divided}"):
        await _move(BEFORE, up=False)


async def test_the_downgrade_keeps_the_splits_otherwise(before_splits: None) -> None:
    await _move(SPLITS, up=True)
    account, first, _ = await _seed_account_and_categories()
    row = await _row(account, -700, first, 1)
    await _split(row, -700, first)

    await _move(BEFORE, up=False)

    assert await _splits_of(row) == [(-700, first)]
