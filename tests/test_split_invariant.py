"""Tests for the database rule that a transaction's splits add up, checked at commit.

The test session never really commits, so these tests commit for real with `RealDb`."""

from datetime import date

import pytest
from httpx import AsyncClient
from psycopg.errors import CheckViolation, UniqueViolation
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingest import NORMALIZER_VERSION
from app.matches import create_match
from app.models import ImportBatch, Transaction, TransactionSplit
from app.schemas import TransferMatchCreate
from app.void import void_batch
from tests.error_helpers import details_of, error_of
from tests.factories import make_account
from tests.import_helpers import AUTH
from tests.real_commits import RealDb

pytestmark = pytest.mark.asyncio(loop_scope="session")

type Split = tuple[int, int | None]


async def _commit_row(
    real: RealDb, amount: int, splits: list[Split]
) -> tuple[AsyncSession, int, int]:
    """Commits an imported row with the given (amount, category) splits.

    Returns the session, the row's id and its batch id. A refused commit raises."""
    account_id = await real.account()
    session = real.session()
    batch = ImportBatch(
        account_id=account_id,
        filename="export.csv",
        size=0,
        file_sha256=f"sha-{account_id}",
        raw_bytes=b"",
        bank_profile="abn_amro",
        normalizer_version=NORMALIZER_VERSION,
        rows_read=1,
        inserted=1,
        skipped=0,
    )
    session.add(batch)
    await session.flush()
    row = Transaction(
        account_id=account_id,
        import_batch_id=batch.id,
        booked_on=date(2026, 1, 15),
        amount_cents=amount,
        description="row",
        raw_description="row",
        normalizer_version=NORMALIZER_VERSION,
    )
    session.add(row)
    await session.flush()
    session.add_all(
        TransactionSplit(transaction_id=row.id, amount_cents=cents, category_id=category)
        for cents, category in splits
    )
    await session.commit()
    return session, row.id, batch.id


async def test_a_row_whose_splits_add_up_commits(real: RealDb) -> None:
    category = await real.category()

    session, row_id, _ = await _commit_row(real, -1_000, [(-400, category), (-600, None)])

    count = await session.scalar(
        select(func.count())
        .select_from(TransactionSplit)
        .where(TransactionSplit.transaction_id == row_id)
    )
    assert count == 2


async def test_a_zero_amount_row_commits_with_one_zero_split(real: RealDb) -> None:
    await _commit_row(real, 0, [(0, None)])


@pytest.mark.parametrize("amount", [0, -1])
async def test_a_zero_amount_row_needs_exactly_one_zero_split(real: RealDb, amount: int) -> None:
    category = await real.category()
    splits: list[Split] = [(0, category), (amount, None)] if amount else []

    with pytest.raises(IntegrityError, match="do not add up"):
        await _commit_row(real, 0, splits)


async def test_a_commit_is_refused_when_the_splits_do_not_sum_to_the_row(real: RealDb) -> None:
    with pytest.raises(IntegrityError, match="do not add up"):
        await _commit_row(real, -1_000, [(-900, None)])


async def test_a_commit_is_refused_for_a_split_of_the_wrong_sign(real: RealDb) -> None:
    category = await real.category()

    with pytest.raises(IntegrityError, match="do not add up"):
        await _commit_row(real, -1_000, [(-1_500, category), (500, None)])


async def test_a_commit_is_refused_for_a_zero_split_on_a_nonzero_row(real: RealDb) -> None:
    category = await real.category()

    with pytest.raises(IntegrityError, match="do not add up"):
        await _commit_row(real, -1_000, [(-1_000, category), (0, None)])


async def test_a_commit_is_refused_for_a_transaction_with_no_split(real: RealDb) -> None:
    with pytest.raises(IntegrityError, match="do not add up"):
        await _commit_row(real, -1_000, [])


async def test_a_second_remainder_is_refused(real: RealDb) -> None:
    with pytest.raises(IntegrityError, match="uq_transaction_splits_one_remainder"):
        await _commit_row(real, -1_000, [(-400, None), (-600, None)])


async def test_a_split_edit_that_breaks_the_sum_is_refused_at_commit(real: RealDb) -> None:
    category = await real.category()
    session, row_id, _ = await _commit_row(real, -1_000, [(-400, category), (-600, None)])
    split = await session.scalar(
        select(TransactionSplit).where(
            TransactionSplit.transaction_id == row_id, TransactionSplit.category_id.is_(None)
        )
    )
    assert split is not None
    split.amount_cents = -500

    with pytest.raises(IntegrityError, match="do not add up"):
        await session.commit()


async def test_a_void_still_commits(real: RealDb) -> None:
    category = await real.category()
    session, row_id, batch_id = await _commit_row(real, -1_000, [(-400, category), (-600, None)])

    await void_batch(session, batch_id, "bad export")
    await session.commit()

    assert await session.get(Transaction, row_id) is None
    left = await session.scalar(
        select(func.count())
        .select_from(TransactionSplit)
        .where(TransactionSplit.transaction_id == row_id)
    )
    assert left == 0


async def test_a_void_that_restores_a_surviving_row_still_commits(real: RealDb) -> None:
    fees = await real.category()
    session, survivor_id, _ = await _commit_row(real, -1_000, [(-1_000, None)])
    other_session, leaving_id, leaving_batch = await _commit_row(real, 900, [(900, None)])
    await create_match(
        session,
        TransferMatchCreate(source_id=survivor_id, destination_id=leaving_id, gap_category_id=fees),
    )
    await session.commit()

    await void_batch(other_session, leaving_batch, "bad export")
    await other_session.commit()

    left = (
        await other_session.scalars(
            select(TransactionSplit.amount_cents).where(
                TransactionSplit.transaction_id == survivor_id
            )
        )
    ).all()
    assert left == [-1_000]


async def test_an_unknown_account_is_still_an_unknown_reference(client: AsyncClient) -> None:
    response = await client.post(
        "/transactions",
        json={
            "account_id": 999_999,
            "booked_on": "2026-03-10",
            "amount_cents": -100,
            "description": "Nowhere",
        },
        headers=AUTH,
    )

    assert (response.status_code, error_of(response).code) == (422, "unknown_reference")
    assert details_of(response)[0]["loc"] == ["body", "account_id"]


async def test_a_repeated_row_is_a_409(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = await make_account(session)

    async def duplicate() -> None:
        raise IntegrityError("INSERT", {}, UniqueViolation())

    monkeypatch.setattr(session, "commit", duplicate)

    response = await client.post(
        "/transactions",
        json={
            "account_id": account.id,
            "booked_on": "2026-03-10",
            "amount_cents": -100,
            "description": "Twice",
        },
        headers=AUTH,
    )

    assert (response.status_code, error_of(response).code) == (409, "already_exists")
    assert details_of(response) is None


async def test_a_refused_split_sum_is_never_reported_as_an_unknown_id(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = await make_account(session)

    async def refuse() -> None:
        raise IntegrityError("COMMIT", {}, CheckViolation())

    monkeypatch.setattr(session, "commit", refuse)

    with pytest.raises(IntegrityError):
        await client.post(
            "/transactions",
            json={
                "account_id": account.id,
                "booked_on": "2026-03-10",
                "amount_cents": -100,
                "description": "Broken",
            },
            headers=AUTH,
        )
