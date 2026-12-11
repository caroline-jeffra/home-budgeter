"""Matching two transactions as one transfer between owned accounts.

A match owns its two rows' splits: they cannot be written while it exists. When the two
amounts differ, the gap, such as a fee taken in transit, becomes a split in a category the
caller names, on the larger-magnitude row; it counts in the budget and the rest does not."""

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.categories import read_for_use, require_active
from app.models import (
    CategoryKind,
    Transaction,
    TransactionSplit,
    TransferMatch,
    TransferMatchRow,
)
from app.schemas import TransferMatchCreate, TransferMatchRead
from app.splits import derive_category, read_splits


def _error(code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


async def lock_rows(session: AsyncSession, ids: list[int]) -> dict[int, Transaction]:
    """The transactions read fresh under row locks taken in id order, by id; unknown ids 404."""
    rows = (
        await session.scalars(
            select(Transaction)
            .where(Transaction.id.in_(ids))
            .order_by(Transaction.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    found = {row.id: row for row in rows}
    unknown = sorted(set(ids) - found.keys())
    if unknown:
        raise _error(
            status.HTTP_404_NOT_FOUND,
            f"No transactions with ids {', '.join(map(str, unknown))}",
        )
    return found


async def read_match(session: AsyncSession, match: TransferMatch) -> TransferMatchRead:
    """A match with its two amounts and its gap."""
    amounts = {
        row_id: amount
        for row_id, amount in (
            await session.execute(
                select(Transaction.id, Transaction.amount_cents).where(
                    Transaction.id.in_([match.source_id, match.destination_id])
                )
            )
        ).all()
    }
    gap_cents = 0
    gap_category_id = None
    if match.gap_split_id is not None:
        gap = await session.get(TransactionSplit, match.gap_split_id, populate_existing=True)
        assert gap is not None
        gap_cents = gap.amount_cents
        gap_category_id = gap.category_id
    return TransferMatchRead(
        id=match.id,
        source_id=match.source_id,
        destination_id=match.destination_id,
        source_amount_cents=amounts[match.source_id],
        destination_amount_cents=amounts[match.destination_id],
        gap_split_id=match.gap_split_id,
        gap_cents=gap_cents,
        gap_category_id=gap_category_id,
    )


async def create_match(session: AsyncSession, payload: TransferMatchCreate) -> TransferMatch:
    """Match two rows, checking in this order: unknown row 404, same account 422, source not
    an outflow or destination not an inflow 422, a row already matched 409, a row split
    across categories 409, a gap category missing or not needed 422, then the gap category
    unknown 404, deactivated 409 or transfer-kind 422. Does not commit."""
    rows = await lock_rows(session, [payload.source_id, payload.destination_id])
    source, destination = rows[payload.source_id], rows[payload.destination_id]
    if source.account_id == destination.account_id:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "A transfer is between two accounts; both transactions are in the same one",
        )
    if source.amount_cents >= 0 or destination.amount_cents <= 0:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "The source must be an outflow (negative) and the destination an inflow (positive)",
        )
    taken = (
        await session.scalars(
            select(TransferMatchRow.transaction_id)
            .where(TransferMatchRow.transaction_id.in_(rows))
            .order_by(TransferMatchRow.transaction_id)
        )
    ).all()
    if taken:
        raise _error(
            status.HTTP_409_CONFLICT,
            f"Transactions {', '.join(map(str, taken))} are already in a transfer match",
        )
    split_of = {row_id: await read_splits(session, row_id) for row_id in sorted(rows)}
    divided = [row_id for row_id, splits in split_of.items() if len(splits) > 1]
    if divided:
        raise _error(
            status.HTTP_409_CONFLICT,
            f"Transactions {', '.join(map(str, divided))} are split across categories; "
            "delete their extra splits first",
        )

    gap = abs(source.amount_cents) - abs(destination.amount_cents)
    if gap == 0 and payload.gap_category_id is not None:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "The amounts are equal, so there is no gap to categorize; leave gap_category_id out",
        )
    if gap != 0 and payload.gap_category_id is None:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"The amounts differ by {abs(gap)} cents; name a gap_category_id for the difference",
        )
    category = None
    if payload.gap_category_id is not None:
        category = await read_for_use(session, payload.gap_category_id)
        if category is None:
            raise _error(
                status.HTTP_404_NOT_FOUND, f"No category with id {payload.gap_category_id}"
            )
        require_active(category)
        if category.kind is CategoryKind.TRANSFER:
            raise _error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"{category.name} is a transfer category; the gap is real money, not a transfer",
            )

    gap_split = None
    if category is not None:
        larger = source if gap > 0 else destination
        gap_amount = -abs(gap) if larger.amount_cents < 0 else abs(gap)
        [only] = split_of[larger.id]
        only.amount_cents -= gap_amount
        gap_split = TransactionSplit(
            transaction_id=larger.id, category_id=category.id, amount_cents=gap_amount
        )
        session.add(gap_split)
        await session.flush()
    match = TransferMatch(
        source_id=source.id,
        destination_id=destination.id,
        gap_split_id=None if gap_split is None else gap_split.id,
    )
    session.add(match)
    await session.flush()
    session.add_all(
        [
            TransferMatchRow(transaction_id=source.id, match_id=match.id, side="source"),
            TransferMatchRow(transaction_id=destination.id, match_id=match.id, side="destination"),
        ]
    )
    await session.flush()
    for row in rows.values():
        derive_category(row, await read_splits(session, row.id))
    await session.flush()
    return match


async def delete_match(session: AsyncSession, match_id: int) -> None:
    """Unmatch: delete the match, then its gap split, then restore the row's single split.

    The rows keep their `categorized_by`, and their `category_id` is derived again from the
    one split each is left with. An unknown match is a 404. Does not commit."""
    found = await session.get(TransferMatch, match_id)
    if found is None:
        raise _error(status.HTTP_404_NOT_FOUND, f"No transfer match with id {match_id}")
    rows = await lock_rows(session, [found.source_id, found.destination_id])
    match = await session.get(TransferMatch, match_id, populate_existing=True)
    if match is None:
        raise _error(status.HTTP_404_NOT_FOUND, f"No transfer match with id {match_id}")
    gap_split_id = match.gap_split_id
    await session.delete(match)
    await session.flush()
    if gap_split_id is not None:
        gap = await session.get(TransactionSplit, gap_split_id, populate_existing=True)
        assert gap is not None
        await session.delete(gap)
        await session.flush()
    for row in rows.values():
        splits = await read_splits(session, row.id)
        if len(splits) == 1:
            splits[0].amount_cents = row.amount_cents
        derive_category(row, splits)
    await session.flush()
