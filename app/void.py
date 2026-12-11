"""Voiding an import batch: delete its transactions, keep the batch as the audit record."""

from typing import Any, cast

from sqlalchemy import CursorResult, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    CategoryRule,
    ImportBatch,
    Transaction,
    TransactionSplit,
    TransferMatch,
)
from app.splits import derive_category, read_splits


class VoidConflict(ValueError):
    """The batch's transfer matches kept changing while it was being locked; try again."""


async def _matches_touching(session: AsyncSession, batch_id: int) -> list[TransferMatch]:
    """The matches with a row in the batch, read fresh."""
    batch_rows = select(Transaction.id).where(Transaction.import_batch_id == batch_id)
    return list(
        (
            await session.scalars(
                select(TransferMatch)
                .where(
                    or_(
                        TransferMatch.source_id.in_(batch_rows),
                        TransferMatch.destination_id.in_(batch_rows),
                    )
                )
                .order_by(TransferMatch.id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )


async def _partners(session: AsyncSession, batch_id: int) -> tuple[list[TransferMatch], set[int]]:
    """The matches touching the batch, and the ids of their rows outside it."""
    matches = await _matches_touching(session, batch_id)
    ids = {m.source_id for m in matches} | {m.destination_id for m in matches}
    inside = set(
        (
            await session.scalars(
                select(Transaction.id).where(
                    Transaction.import_batch_id == batch_id, Transaction.id.in_(ids)
                )
            )
        ).all()
    )
    return matches, ids - inside


async def _lock_batch_and_partners(
    session: AsyncSession, batch_id: int
) -> tuple[list[TransferMatch], dict[int, Transaction]]:
    """Lock the batch's rows and its match partners in id order; return the matches and partners.

    The partners are read unlocked first, so the locks can be taken in one id-ordered pass;
    the matches are then read again, and if the partner set moved meanwhile the locks are
    taken once more with the new set. A second change is a `VoidConflict`."""
    _, partners = await _partners(session, batch_id)
    for _attempt in range(2):
        locked = {
            row.id: row
            for row in (
                await session.scalars(
                    select(Transaction)
                    .where(
                        or_(Transaction.import_batch_id == batch_id, Transaction.id.in_(partners))
                    )
                    .order_by(Transaction.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        }
        matches, now = await _partners(session, batch_id)
        if now == partners:
            return matches, {row_id: locked[row_id] for row_id in partners}
        partners = now
    raise VoidConflict(f"transfer matches of import batch {batch_id} keep changing; retry the void")


async def void_batch(session: AsyncSession, batch_id: int, reason: str) -> int:
    """Delete one import batch's transactions and stamp the batch voided, returning the count

    Does not commit; the caller owns the transaction."""
    reason = reason.strip()
    if not reason:
        raise ValueError("a void needs a reason")

    batch = await session.get(ImportBatch, batch_id, with_for_update=True)
    if batch is None:
        raise ValueError(f"no import batch {batch_id}")
    if batch.voided_at is not None:
        raise ValueError(
            f"import batch {batch_id} was already voided at {batch.voided_at:%Y-%m-%d %H:%M}:"
            f"{batch.void_reason}"
        )

    matches, survivors = await _lock_batch_and_partners(session, batch_id)
    await session.execute(select(func.set_config("app.void_batch_id", str(batch_id), True)))
    batch_rows = select(Transaction.id).where(Transaction.import_batch_id == batch_id)
    # The matches go first. A gap split on a surviving row is then removed and the row's
    # single split restored, so it reads as it did before the match.
    gaps_on_survivors = []
    for match in matches:
        if match.gap_split_id is not None:
            gap = await session.get(TransactionSplit, match.gap_split_id, populate_existing=True)
            if gap is not None and gap.transaction_id in survivors:
                gaps_on_survivors.append(gap)
        await session.delete(match)
    await session.flush()
    for gap in gaps_on_survivors:
        survivor = survivors[gap.transaction_id]
        await session.delete(gap)
        await session.flush()
        splits = await read_splits(session, survivor.id)
        if len(splits) == 1:
            splits[0].amount_cents = survivor.amount_cents
        derive_category(survivor, splits)
    await session.flush()
    await session.execute(
        delete(TransactionSplit).where(TransactionSplit.transaction_id.in_(batch_rows))
    )
    # A rule outlives the row it was confirmed against; it keeps its token.
    await session.execute(
        update(CategoryRule)
        .where(CategoryRule.source_transaction_id.in_(batch_rows))
        .values(source_transaction_id=None)
    )
    result = cast(
        CursorResult[Any],
        await session.execute(delete(Transaction).where(Transaction.import_batch_id == batch_id)),
    )

    batch.voided_at = func.now()
    batch.void_reason = reason
    await session.flush()
    return result.rowcount
