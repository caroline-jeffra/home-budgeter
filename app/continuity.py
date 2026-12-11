"""Balance continuity: the chain of imported rows, and where it breaks."""

import logging
from dataclasses import dataclass
from datetime import date
from itertools import product
from typing import Any

from sqlalchemy import ColumnElement, Row, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Transaction

logger = logging.getLogger(__name__)

MAX_MERGE_STATES = 200_000
"""The most DP states one `chain_breaks` call may spend; days past it keep the batch order."""


@dataclass(frozen=True)
class ChainBreak:
    """A row whose opening balance is not the previous row's closing balance."""

    transaction_id: int
    booked_on: date
    import_batch_id: int
    expected_before_cents: int
    actual_before_cents: int


@dataclass(frozen=True)
class _Row:
    """One chained row, as the day merge sees it."""

    id: int
    booked_on: date
    batch: int
    line_no: int | None
    before: int
    after: int | None

    @property
    def order(self) -> tuple[int, bool, int, int]:
        """The `(batch, line_no, id)` order, a null `line_no` last, as in SQL."""
        return (self.batch, self.line_no is None, self.line_no or 0, self.id)


_CHAIN_COLUMNS = (
    Transaction.id,
    Transaction.booked_on,
    Transaction.import_batch_id,
    Transaction.line_no,
    Transaction.balance_before_cents,
    Transaction.balance_after_cents,
)


def _row(record: Row[Any]) -> _Row:
    return _Row(*record._tuple())


def _step(running: int | None, row: _Row) -> bool:
    """True when `row` does not open on the running balance."""
    return running is not None and row.before != running


def _chain_filter(account_id: int) -> tuple[ColumnElement[bool], ...]:
    """The account's chained rows: imported, with an opening balance."""
    return (
        Transaction.account_id == account_id,
        Transaction.balance_before_cents.is_not(None),
        Transaction.import_batch_id.is_not(None),
    )


# Ties on `(booked_on, batch, line_no)` fall to the id, so every run sees the same chain.
_CHAIN_ORDER = (
    Transaction.booked_on,
    Transaction.import_batch_id,
    Transaction.line_no,
    Transaction.id,
)


def _merge_day(rows: list[_Row], start: int | None, budget: int) -> tuple[list[_Row] | None, int]:
    """The order of one shared day's rows with the fewest breaks, and the DP states it used.

    None, using no states, when the day would need more than `budget`.

    Each batch's rows keep their `line_no` order and the day opens on `start` (None: no row
    before, so the first row is no break). The cost-to-go is computed from every state, then the
    order is built forward taking the lowest `(batch, line_no)` head among the cheapest, so the
    result is lexicographically minimal among the minimal-break orders."""
    queues: dict[int, list[_Row]] = {}
    for row in sorted(rows, key=lambda r: r.order):
        queues.setdefault(row.batch, []).append(row)
    lanes = list(queues.values())
    sizes = tuple(len(lane) for lane in lanes)
    states = len(lanes)
    for size in sizes:
        states *= size + 1
    if states > budget:
        return None, 0

    def running_after(position: tuple[int, ...], last: int | None) -> int | None:
        return start if last is None else lanes[last][position[last] - 1].after

    def advance(position: tuple[int, ...], lane: int) -> tuple[int, ...]:
        return position[:lane] + (position[lane] + 1,) + position[lane + 1 :]

    cost_to_go: dict[tuple[tuple[int, ...], int | None], int] = {}
    # Every successor of a position is lexicographically greater, so walk them backwards.
    for position in reversed(list(product(*(range(size + 1) for size in sizes)))):
        for tail in (None, *range(len(lanes))):
            if (tail is None) != (not any(position)):
                continue
            if tail is not None and position[tail] == 0:
                continue
            running = running_after(position, tail)
            costs = [
                _step(running, lane_rows[position[lane]])
                + cost_to_go[advance(position, lane), lane]
                for lane, lane_rows in enumerate(lanes)
                if position[lane] < sizes[lane]
            ]
            cost_to_go[position, tail] = min(costs, default=0)

    ordered: list[_Row] = []
    position = (0,) * len(lanes)
    last = None
    while position != sizes:
        running = running_after(position, last)
        best: tuple[tuple[int, tuple[int, bool, int, int]], int] | None = None
        for lane, lane_rows in enumerate(lanes):
            if position[lane] == sizes[lane]:
                continue
            head = lane_rows[position[lane]]
            key = (_step(running, head) + cost_to_go[advance(position, lane), lane], head.order)
            if best is None or key < best[0]:
                best = (key, lane)
        assert best is not None
        last = best[1]
        ordered.append(lanes[last][position[last]])
        position = advance(position, last)
    return ordered, states


async def chain_breaks(session: AsyncSession, account_id: int) -> list[ChainBreak]:
    """Every break in an account's balance chain, in chain order.

    The chain is the account's imported rows in order. Manual transactions have no balance and sit
    outside it.

    Rows order by `(booked_on, import_batch_id, line_no)` except on a shared day, one holding rows
    from two or more batches: there each batch keeps its file order and the batches interleave to
    follow the balances, so a file filling a hole mid-day does not break the chain."""
    breaks = await _sql_breaks(session, account_id)
    shared = sorted(
        (
            await session.scalars(
                select(Transaction.booked_on)
                .where(*_chain_filter(account_id))
                .group_by(Transaction.booked_on)
                .having(func.count(func.distinct(Transaction.import_batch_id)) > 1)
            )
        ).all()
    )
    if not shared:
        return breaks
    return await _merge_shared_days(session, account_id, breaks, shared)


async def _merge_shared_days(
    session: AsyncSession, account_id: int, sql_breaks: list[ChainBreak], days: list[date]
) -> list[ChainBreak]:
    """Replace the SQL breaks on and just after each shared day with the merged day's breaks."""
    shared = set(days)
    by_day: dict[date, list[_Row]] = {}
    for record in await session.execute(
        select(*_CHAIN_COLUMNS).where(*_chain_filter(account_id), Transaction.booked_on.in_(days))
    ):
        by_day.setdefault(record.booked_on, []).append(_row(record))

    closes: dict[date, int | None] = {}
    budget = MAX_MERGE_STATES
    unmerged: list[date] = []
    merged: list[ChainBreak] = []
    rechecked: set[int] = set()
    for day in days:
        previous = (
            await session.execute(
                select(*_CHAIN_COLUMNS)
                .where(*_chain_filter(account_id), Transaction.booked_on < day)
                .order_by(*(column.desc() for column in _CHAIN_ORDER))
                .limit(1)
            )
        ).first()
        start = None
        if previous is not None:
            start = closes.get(previous.booked_on, previous.balance_after_cents)

        # A concurrent void may have removed the day since it was found shared.
        rows = by_day.get(day, [])
        order, used = _merge_day(rows, start, budget)
        budget -= used
        if order is None:
            unmerged.append(day)
            order = sorted(rows, key=lambda r: r.order)
        running = start
        for row in order:
            if _step(running, row):
                assert running is not None
                merged.append(ChainBreak(row.id, row.booked_on, row.batch, running, row.before))
            running = row.after
        closes[day] = running

        following = (
            await session.execute(
                select(*_CHAIN_COLUMNS)
                .where(*_chain_filter(account_id), Transaction.booked_on > day)
                .order_by(*_CHAIN_ORDER)
                .limit(1)
            )
        ).first()
        if following is not None and following.booked_on not in shared:
            next_row = _row(following)
            rechecked.add(next_row.id)
            if _step(running, next_row):
                assert running is not None
                merged.append(
                    ChainBreak(
                        next_row.id, next_row.booked_on, next_row.batch, running, next_row.before
                    )
                )

    if unmerged:
        logger.warning(
            "account %s: %d shared days past the merge budget kept the batch order, first %s",
            account_id,
            len(unmerged),
            unmerged[0],
        )
    kept = [
        b for b in sql_breaks if b.booked_on not in shared and b.transaction_id not in rechecked
    ]
    return sorted(merged + kept, key=lambda b: b.booked_on)


async def _sql_breaks(session: AsyncSession, account_id: int) -> list[ChainBreak]:
    """The breaks in the `(booked_on, import_batch_id, line_no)` order, by window function."""
    previous_after = (
        func.lag(Transaction.balance_after_cents)
        .over(order_by=_CHAIN_ORDER)
        .label("previous_after")
    )
    chain = (
        select(
            Transaction.id,
            Transaction.booked_on,
            Transaction.import_batch_id,
            Transaction.line_no,
            Transaction.balance_before_cents,
            previous_after,
        )
        .where(*_chain_filter(account_id))
        .subquery()
    )
    result = await session.execute(
        select(chain)
        .where(chain.c.previous_after != chain.c.balance_before_cents)
        .order_by(chain.c.booked_on, chain.c.import_batch_id, chain.c.line_no, chain.c.id)
    )
    return [
        ChainBreak(
            transaction_id=row.id,
            booked_on=row.booked_on,
            import_batch_id=row.import_batch_id,
            expected_before_cents=row.previous_after,
            actual_before_cents=row.balance_before_cents,
        )
        for row in result
    ]


@dataclass(frozen=True)
class ContinuityReport:
    """What one import did to an account's balance chain."""

    gaps_opened: list[ChainBreak]
    gaps_closed: list[ChainBreak]
    conflicts: list[ChainBreak]


def classify(
    before: list[ChainBreak],
    after: list[ChainBreak],
    overlap: tuple[date, date] | None,
) -> ContinuityReport:
    """Sort the breaks an import created or removed.

    New breaks dated inside `overlap` are conflicts; the rest are gaps.
    Breaks present before and gone after are closed."""
    before_ids = {b.transaction_id for b in before}
    after_ids = {b.transaction_id for b in after}
    opened = [b for b in after if b.transaction_id not in before_ids]
    conflicts = [
        b for b in opened if overlap is not None and overlap[0] <= b.booked_on <= overlap[1]
    ]
    return ContinuityReport(
        gaps_opened=[b for b in opened if b not in conflicts],
        gaps_closed=[b for b in before if b.transaction_id not in after_ids],
        conflicts=conflicts,
    )


async def overlap_window(
    session: AsyncSession, account_id: int, import_batch_id: int
) -> tuple[date, date] | None:
    """The dates on which this batch's rows meet rows already stored.

    The span of earlier imported rows inside the batch's own date range; None when
    the batch only extends the account or fills a hole."""
    batch_start, batch_end = (
        await session.execute(
            select(func.min(Transaction.booked_on), func.max(Transaction.booked_on)).where(
                Transaction.import_batch_id == import_batch_id
            )
        )
    ).one()
    if batch_start is None:
        return None
    start, end = (
        await session.execute(
            select(func.min(Transaction.booked_on), func.max(Transaction.booked_on)).where(
                Transaction.account_id == account_id,
                Transaction.balance_before_cents.is_not(None),
                Transaction.import_batch_id != import_batch_id,
                Transaction.booked_on.between(batch_start, batch_end),
            )
        )
    ).one()
    return None if start is None else (start, end)
