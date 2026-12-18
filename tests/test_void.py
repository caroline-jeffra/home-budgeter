"""Tests for voiding an import batch."""

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app import cli
from app.cli import build_parser
from app.ingest import import_rows
from app.matches import create_match
from app.models import (
    Account,
    CategorizedBy,
    ImportBatch,
    Transaction,
    TransactionSplit,
    TransferMatch,
    TransferMatchRow,
)
from app.schemas import TransferMatchCreate
from app.void import void_batch
from tests.factories import (
    make_account,
    make_category,
    make_import_batch,
    make_transaction,
    make_transfer_match,
)
from tests.test_ingest import BEA_LINE, HEADER, TRTP_LINE


async def _imported_batch(
    session: AsyncSession, account: Account, line: str = TRTP_LINE
) -> ImportBatch:
    """Imports one row into a new batch on the account."""
    batch = await make_import_batch(session, account, raw_bytes=b"raw export")
    await import_rows(session, account, [HEADER, line], import_batch_id=batch.id)
    return batch


async def _rows_in(session: AsyncSession, batch: ImportBatch) -> list[Transaction]:
    """The transactions still stored for a batch."""
    stmt = select(Transaction).where(Transaction.import_batch_id == batch.id)
    return list((await session.scalars(stmt)).all())


async def test_void_deletes_the_batch_rows_and_keeps_the_batch(session: AsyncSession) -> None:
    account = await make_account(session)
    batch = await _imported_batch(session, account)

    deleted = await void_batch(session, batch.id, "  bank restated 08-08  ")

    assert deleted == 1
    assert await _rows_in(session, batch) == []
    await session.refresh(batch, ["voided_at", "void_reason", "raw_bytes"])
    assert batch.raw_bytes == b"raw export"
    assert batch.voided_at is not None
    assert batch.void_reason == "bank restated 08-08"


async def test_void_leaves_other_batches_alone(session: AsyncSession) -> None:
    account = await make_account(session)
    voided = await _imported_batch(session, account, TRTP_LINE)
    kept = await _imported_batch(session, account, BEA_LINE)

    await void_batch(session, voided.id, "bad export")

    assert len(await _rows_in(session, kept)) == 1


async def test_void_rejects_an_unknown_batch(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="no import batch"):
        await void_batch(session, 999_999, "typo")


async def test_void_rejects_a_voided_batch(session: AsyncSession) -> None:
    account = await make_account(session)
    batch = await _imported_batch(session, account)
    await void_batch(session, batch.id, "first reason")

    with pytest.raises(ValueError, match="already voided"):
        await void_batch(session, batch.id, "second reason")

    await session.refresh(batch, ["void_reason"])
    assert batch.void_reason == "first reason"


@pytest.mark.parametrize("reason", ["", "   "])
async def test_void_rejects_a_blank_reason(session: AsyncSession, reason: str) -> None:
    account = await make_account(session)
    batch = await _imported_batch(session, account)

    with pytest.raises(ValueError, match="needs a reason"):
        await void_batch(session, batch.id, reason)


async def test_void_deletes_splits_first(session: AsyncSession) -> None:
    account = await make_account(session)
    batch = await _imported_batch(session, account)
    [row] = await _rows_in(session, batch)
    split = await session.scalar(
        select(TransactionSplit).where(TransactionSplit.transaction_id == row.id)
    )
    assert split is not None

    await void_batch(session, batch.id, "bad export")

    stmt = select(TransactionSplit).where(TransactionSplit.id == split.id)
    assert await session.scalar(stmt) is None


async def test_void_deletes_transfer_matches_first(session: AsyncSession) -> None:
    account = await make_account(session)
    batch = await _imported_batch(session, account)
    [row] = await _rows_in(session, batch)
    match = await make_transfer_match(session, source=row)

    await void_batch(session, batch.id, "bad export")

    stmt = select(TransferMatch).where(TransferMatch.id == match.id)
    assert await session.scalar(stmt) is None


def test_void_requires_a_reason() -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["void", "1"])


class _Deadlock(Exception):
    sqlstate = "40P01"


def test_a_void_that_loses_a_deadlock_says_to_retry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def deadlocked(batch_id: int, reason: str) -> int:
        raise OperationalError("SELECT", {}, _Deadlock())

    monkeypatch.setattr(cli, "_void", deadlocked)

    assert cli.main(["void", "7", "--reason", "wrong file"]) == 1
    assert "import batch 7 is busy; nothing was voided, retry" in capsys.readouterr().err


async def _splits_of(session: AsyncSession, row: Transaction) -> list[tuple[int | None, int]]:
    rows = await session.scalars(
        select(TransactionSplit)
        .where(TransactionSplit.transaction_id == row.id)
        .order_by(TransactionSplit.id)
        .execution_options(populate_existing=True)
    )
    return [(s.category_id, s.amount_cents) for s in rows.all()]


async def test_void_restores_a_surviving_row_whose_gap_split_sat_on_it(
    session: AsyncSession,
) -> None:
    groceries = await make_category(session)
    fees = await make_category(session)
    voided = await make_import_batch(session)
    kept = await make_import_batch(session)
    survivor = await make_transaction(
        session,
        amount_cents=-50_000,
        category_id=groceries.id,
        categorized_by=CategorizedBy.MANUAL,
        import_batch_id=kept.id,
    )
    leaving = await make_transaction(session, amount_cents=49_850, import_batch_id=voided.id)
    await create_match(
        session,
        TransferMatchCreate(
            source_id=survivor.id, destination_id=leaving.id, gap_category_id=fees.id
        ),
    )
    assert await _splits_of(session, survivor) == [(groceries.id, -49_850), (fees.id, -150)]

    await void_batch(session, voided.id, "bad export")

    assert await _splits_of(session, survivor) == [(groceries.id, -50_000)]
    await session.refresh(survivor)
    assert (survivor.category_id, survivor.categorized_by) == (
        groceries.id,
        CategorizedBy.MANUAL,
    )
    assert (await session.scalars(select(TransferMatch))).all() == []
    assert (await session.scalars(select(TransferMatchRow))).all() == []


async def test_void_leaves_a_surviving_partner_as_it_was_when_the_gap_leaves_with_the_batch(
    session: AsyncSession,
) -> None:
    fees = await make_category(session)
    voided = await make_import_batch(session)
    kept = await make_import_batch(session)
    leaving = await make_transaction(session, amount_cents=-50_000, import_batch_id=voided.id)
    survivor = await make_transaction(session, amount_cents=49_850, import_batch_id=kept.id)
    await create_match(
        session,
        TransferMatchCreate(
            source_id=leaving.id, destination_id=survivor.id, gap_category_id=fees.id
        ),
    )

    await void_batch(session, voided.id, "bad export")

    assert await _splits_of(session, survivor) == [(None, 49_850)]
    assert (await session.scalars(select(TransferMatch))).all() == []


async def test_void_of_a_batch_holding_both_rows_removes_the_match_and_the_gap(
    session: AsyncSession,
) -> None:
    fees = await make_category(session)
    batch = await make_import_batch(session)
    source = await make_transaction(session, amount_cents=-50_000, import_batch_id=batch.id)
    destination = await make_transaction(session, amount_cents=49_850, import_batch_id=batch.id)
    await create_match(
        session,
        TransferMatchCreate(
            source_id=source.id, destination_id=destination.id, gap_category_id=fees.id
        ),
    )

    deleted = await void_batch(session, batch.id, "bad export")

    assert deleted == 2
    assert (await session.scalars(select(TransferMatch))).all() == []
    assert (await session.scalars(select(TransactionSplit))).all() == []
