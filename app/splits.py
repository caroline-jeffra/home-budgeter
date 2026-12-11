"""Splitting a transaction across categories.

A transaction's splits always add up to it. The one split with no category is the remainder:
the part nobody has put in an envelope yet. Lowering or deleting a split moves its amount to
the remainder; raising one, or carving a new one, takes from it."""

from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CategorizedBy, Transaction, TransactionSplit, TransferMatch
from app.schemas import SplitRead, TransactionRead, TransactionSplitsRead


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


async def lock_transaction(session: AsyncSession, transaction_id: int) -> Transaction:
    """The transaction read fresh under a row lock; an unknown one is a 404."""
    transaction = await session.scalar(
        select(Transaction)
        .where(Transaction.id == transaction_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if transaction is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No transaction with id {transaction_id}",
        )
    return transaction


async def read_splits(session: AsyncSession, transaction_id: int) -> list[TransactionSplit]:
    """A transaction's splits read fresh, oldest first."""
    return list(
        (
            await session.scalars(
                select(TransactionSplit)
                .where(TransactionSplit.transaction_id == transaction_id)
                .order_by(TransactionSplit.id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )


async def match_id_of(session: AsyncSession, transaction_id: int) -> int | None:
    """The transfer match a transaction is on, either side, or None."""
    match_id: int | None = await session.scalar(
        select(TransferMatch.id).where(
            or_(
                TransferMatch.source_id == transaction_id,
                TransferMatch.destination_id == transaction_id,
            )
        )
    )
    return match_id


async def require_unmatched(session: AsyncSession, transaction_id: int) -> None:
    """Refuse a write to the splits of a row a transfer match owns, with a 409."""
    if await match_id_of(session, transaction_id) is not None:
        raise _conflict("This transaction's splits are owned by a transfer match")


def find_split(
    splits: list[TransactionSplit], transaction_id: int, split_id: int
) -> TransactionSplit:
    """The split among a transaction's own; a split of another row is a 404 too."""
    for split in splits:
        if split.id == split_id:
            return split
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"No split {split_id} on transaction {transaction_id}",
    )


def remainder_of(splits: list[TransactionSplit]) -> TransactionSplit | None:
    """The split with no category, if the transaction has one."""
    return next((split for split in splits if split.category_id is None), None)


def require_row_sign(transaction: Transaction, amount_cents: int) -> None:
    """Refuse a zero amount, or one not signed like the row, with a 422 naming the sign."""
    wanted = "negative" if transaction.amount_cents < 0 else "positive"
    if amount_cents == 0 or (amount_cents < 0) != (transaction.amount_cents < 0):
        raise _unprocessable(
            f"A split of this transaction must be {wanted} and not zero; "
            f"the transaction is {transaction.amount_cents} cents"
        )


def _shortfall(remainder: TransactionSplit | None, needed: int) -> HTTPException:
    """The 422 for taking `needed` cents (a magnitude) from a remainder that has too little."""
    available = 0 if remainder is None else abs(remainder.amount_cents)
    return _unprocessable(
        f"The remainder holds {available} cents, short by {needed - available}; "
        "lower another split first"
    )


async def take_from_remainder(
    session: AsyncSession, splits: list[TransactionSplit], cents: int
) -> None:
    """Move `cents` (signed like the row, nonzero) out of the remainder, deleting it at zero."""
    remainder = remainder_of(splits)
    if remainder is None or abs(cents) > abs(remainder.amount_cents):
        raise _shortfall(remainder, abs(cents))
    remainder.amount_cents -= cents
    if remainder.amount_cents == 0:
        splits.remove(remainder)
        await session.delete(remainder)
    await session.flush()


async def give_to_remainder(
    session: AsyncSession,
    transaction: Transaction,
    splits: list[TransactionSplit],
    cents: int,
) -> None:
    """Move `cents` (signed like the row, nonzero) into the remainder, creating it if absent."""
    remainder = remainder_of(splits)
    if remainder is None:
        remainder = TransactionSplit(transaction_id=transaction.id, amount_cents=0)
        session.add(remainder)
        splits.append(remainder)
    remainder.amount_cents += cents
    await session.flush()


def require_remainder(splits: list[TransactionSplit]) -> None:
    """Refuse carving from a transaction that has no remainder, with a 422."""
    if remainder_of(splits) is None:
        raise _unprocessable("This transaction has no remainder to carve from; lower a split first")


def derive_category(transaction: Transaction, splits: list[TransactionSplit]) -> None:
    """Point the row's category at its single split's, or at nothing with two or more."""
    transaction.category_id = splits[0].category_id if len(splits) == 1 else None


def decided_by_hand(transaction: Transaction) -> None:
    """Mark the row as decided by a person, so the rules leave it alone."""
    transaction.categorized_by = CategorizedBy.MANUAL


async def read_all(session: AsyncSession, transaction: Transaction) -> TransactionSplitsRead:
    """The answer of every split endpoint: the row, its splits, and the match it is on."""
    splits = await read_splits(session, transaction.id)
    return TransactionSplitsRead(
        transaction=TransactionRead.model_validate(transaction),
        splits=[
            SplitRead(
                id=split.id,
                category_id=split.category_id,
                amount_cents=split.amount_cents,
                is_remainder=split.category_id is None,
            )
            for split in splits
        ],
        transfer_match_id=await match_id_of(session, transaction.id),
    )
