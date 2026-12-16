"""Budget periods: lookups, lifecycle rules and the totals a period reports."""

from datetime import date, timedelta

from fastapi import status
from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Integer,
    SQLColumnExpression,
    and_,
    case,
    delete,
    func,
    insert,
    literal,
    not_,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.card_payments import unmatched_card_payments
from app.categories import read_for_use, require_active
from app.errors import (
    AllocationImbalanceDetails,
    ApiError,
    ErrorCode,
    conflict,
    invalid,
    not_found,
)
from app.models import (
    Account,
    BankName,
    BudgetAllocation,
    BudgetPeriod,
    Category,
    CategoryKind,
    ImportBatch,
    PeriodState,
    Statement,
    Transaction,
    TransactionSplit,
    TransferMatch,
    TransferMatchRow,
)
from app.schemas import (
    AllocationRead,
    BudgetPeriodActivated,
    BudgetPeriodDetail,
    BudgetStatus,
    EnvelopeStatus,
    IncomeStatus,
    UncategorizedStatus,
    UnmatchedCardPayment,
)


async def get_period(session: AsyncSession, key: str, *, lock: bool = False) -> BudgetPeriod:
    """The period for a `YYYY-MM` key, read fresh; an unknown one is a 404.

    `lock` takes the row lock, so a write cannot interleave with another that locks it."""
    query = (
        select(BudgetPeriod)
        .where(BudgetPeriod.period == key)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update()
    period = await session.scalar(query)
    if period is None:
        raise not_found(f"No budget period {key}")
    return period


def require_open(period: BudgetPeriod) -> None:
    """Refuse a change to a closed period with a 409; planned and active periods may change."""
    if period.state is PeriodState.CLOSED:
        raise conflict(f"Budget period {period.period} is closed", ErrorCode.PERIOD_CLOSED)


def require_non_negative(amount_cents: int, field: str) -> None:
    """Refuse a negative amount with a 422 naming the body field."""
    if amount_cents < 0:
        raise invalid("Amounts cannot be negative", "body", field)


async def prefill_allocations(session: AsyncSession, period: BudgetPeriod) -> int:
    """Copy allocations into a new period from the latest earlier period that has any.

    Only categories that are active, recurring and expense-kind at this moment are copied, so a
    category whose flag changed since is judged by today's flag. No earlier period with
    allocations means no pre-fill. Returns how many allocations were copied."""
    source_id = await session.scalar(
        select(BudgetPeriod.id)
        .where(
            BudgetPeriod.period < period.period,
            select(BudgetAllocation.id)
            .where(BudgetAllocation.budget_period_id == BudgetPeriod.id)
            .exists(),
        )
        .order_by(BudgetPeriod.period.desc())
        .limit(1)
    )
    if source_id is None:
        return 0
    copied = await session.execute(
        insert(BudgetAllocation).from_select(
            ["budget_period_id", "category_id", "allocated_cents"],
            select(
                literal(period.id, Integer),
                BudgetAllocation.category_id,
                BudgetAllocation.allocated_cents,
            )
            .join(Category, Category.id == BudgetAllocation.category_id)
            .where(
                BudgetAllocation.budget_period_id == source_id,
                Category.is_recurring.is_(True),
                Category.kind == CategoryKind.EXPENSE,
                Category.archived_at.is_(None),
            ),
        )
    )
    return int(copied.rowcount)  # type: ignore[attr-defined]


async def allocated_total(session: AsyncSession, period: BudgetPeriod) -> int:
    """The sum of a period's allocations in cents, read fresh."""
    total = await session.scalar(
        select(func.coalesce(func.sum(BudgetAllocation.allocated_cents), 0).cast(BigInteger)).where(
            BudgetAllocation.budget_period_id == period.id
        )
    )
    return int(total or 0)


async def read_period(session: AsyncSession, period: BudgetPeriod) -> BudgetPeriodDetail:
    """A period with its allocations, their total, and whether they sum to expected income."""
    allocations = (
        await session.scalars(
            select(BudgetAllocation)
            .where(BudgetAllocation.budget_period_id == period.id)
            .order_by(BudgetAllocation.category_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    total = await allocated_total(session, period)
    return BudgetPeriodDetail(
        id=period.id,
        period=period.period,
        state=period.state,
        expected_income_cents=period.expected_income_cents,
        allocations=[AllocationRead.model_validate(a) for a in allocations],
        allocated_total_cents=total,
        balanced=total == period.expected_income_cents,
    )


async def set_allocation(
    session: AsyncSession, key: str, category_id: int, allocated_cents: int
) -> AllocationRead:
    """Set or change one expense category's allocation in a planned or active period.

    Checks run before the write, in this order: unknown period 404, unknown category 404,
    closed period 409, deactivated category 409, a category that is not an expense 422,
    a negative amount 422."""
    period = await get_period(session, key, lock=True)
    category = await read_for_use(session, category_id)
    if category is None:
        raise not_found(f"No category with id {category_id}")
    require_open(period)
    require_active(category)
    if category.kind is not CategoryKind.EXPENSE:
        raise invalid(
            f"Only expense categories can be allocated; {category.name} is {category.kind.value}",
            "path",
            "category_id",
        )
    require_non_negative(allocated_cents, "allocated_cents")
    insertion = pg_insert(BudgetAllocation).values(
        budget_period_id=period.id, category_id=category.id, allocated_cents=allocated_cents
    )
    saved = (
        await session.execute(
            insertion.on_conflict_do_update(
                index_elements=[BudgetAllocation.budget_period_id, BudgetAllocation.category_id],
                set_={"allocated_cents": insertion.excluded.allocated_cents},
            ).returning(BudgetAllocation.category_id, BudgetAllocation.allocated_cents)
        )
    ).one()
    return AllocationRead(category_id=saved.category_id, allocated_cents=saved.allocated_cents)


async def remove_allocation(session: AsyncSession, key: str, category_id: int) -> None:
    """Remove one category's allocation from a planned or active period.

    An unknown period or a missing allocation is a 404, which comes before the 409 for a
    closed period."""
    period = await get_period(session, key, lock=True)
    existing = await session.scalar(
        select(BudgetAllocation.id).where(
            BudgetAllocation.budget_period_id == period.id,
            BudgetAllocation.category_id == category_id,
        )
    )
    if existing is None:
        raise not_found(f"Budget period {key} has no allocation for category {category_id}")
    require_open(period)
    await session.execute(delete(BudgetAllocation).where(BudgetAllocation.id == existing))


async def activate_period(session: AsyncSession, key: str) -> BudgetPeriodActivated:
    """Make a planned period the active one, closing every earlier planned or active period.

    The target and every earlier unclosed period are locked first, in id order. Refused with a
    404 for an unknown period, a 409 unless the period is planned and later than every active
    or closed period, and a 422 unless its allocations sum exactly to its expected income, in
    which case nothing changes. Then two ordered statements run: close the earlier periods,
    then activate the target."""
    target = await session.scalar(
        select(BudgetPeriod)
        .where(BudgetPeriod.period == key)
        .execution_options(populate_existing=True)
    )
    if target is None:
        raise not_found(f"No budget period {key}")
    locked = (
        await session.scalars(
            select(BudgetPeriod)
            .where(
                or_(
                    BudgetPeriod.period == key,
                    (BudgetPeriod.period < key) & (BudgetPeriod.state != PeriodState.CLOSED),
                )
            )
            .order_by(BudgetPeriod.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    if target.state is not PeriodState.PLANNED:
        raise conflict(
            f"Budget period {key} is {target.state.value}; only a planned one can be activated",
            ErrorCode.PERIOD_NOT_PLANNED,
        )
    later = await session.scalar(
        select(BudgetPeriod.period)
        .where(
            BudgetPeriod.period > key,
            BudgetPeriod.state.in_([PeriodState.ACTIVE, PeriodState.CLOSED]),
        )
        .limit(1)
    )
    if later is not None:
        raise conflict(
            f"Budget period {later} is already active or closed, and is later than {key}",
            ErrorCode.PERIOD_OUT_OF_ORDER,
        )
    allocated = await allocated_total(session, target)
    if allocated != target.expected_income_cents:
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ErrorCode.ALLOCATION_IMBALANCE,
            "Allocations must sum exactly to the expected income",
            AllocationImbalanceDetails(
                expected_income_cents=target.expected_income_cents,
                allocated_cents=allocated,
                difference_cents=target.expected_income_cents - allocated,
            ),
        )

    earlier = [period for period in locked if period.id != target.id]
    closed = sorted(period.period for period in earlier)
    await session.execute(
        update(BudgetPeriod)
        .where(BudgetPeriod.id.in_([period.id for period in earlier]))
        .values(state=PeriodState.CLOSED)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(BudgetPeriod)
        .where(BudgetPeriod.id == target.id)
        .values(state=PeriodState.ACTIVE)
        .execution_options(synchronize_session=False)
    )
    for period in locked:
        await session.refresh(period)
    detail = await read_period(session, target)
    return BudgetPeriodActivated(**detail.model_dump(), closed_periods=closed)


def _month_bounds(key: str) -> tuple[date, date]:
    """The first day of a `YYYY-MM` month and of the month after it."""
    year, month = int(key[:4]), int(key[5:])
    following = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return date(year, month, 1), following


def in_month(key: str) -> ColumnElement[bool]:
    """Rows whose `transacted_on` falls in the `YYYY-MM` month; it needs no budget period."""
    start, following = _month_bounds(key)
    return and_(Transaction.transacted_on >= start, Transaction.transacted_on < following)


def on_a_match() -> ColumnElement[bool]:
    """Rows on either side of a transfer match."""
    return (
        select(TransferMatchRow.transaction_id)
        .where(TransferMatchRow.transaction_id == Transaction.id)
        .exists()
    )


def is_gap_split() -> ColumnElement[bool]:
    """Splits that are a transfer match's gap: real money, not part of the transfer."""
    return TransactionSplit.id.in_(
        select(TransferMatch.gap_split_id).where(TransferMatch.gap_split_id.is_not(None))
    )


def is_uncategorized() -> ColumnElement[bool]:
    """Rows with a remainder split, the part with no category, that are on no transfer match."""
    return and_(
        select(TransactionSplit.id)
        .where(
            TransactionSplit.transaction_id == Transaction.id,
            TransactionSplit.category_id.is_(None),
        )
        .exists(),
        ~on_a_match(),
    )


def has_split_in(category_id: int) -> ColumnElement[bool]:
    """Rows with any split in the category."""
    return (
        select(TransactionSplit.id)
        .where(
            TransactionSplit.transaction_id == Transaction.id,
            TransactionSplit.category_id == category_id,
        )
        .exists()
    )


def _cents(column: SQLColumnExpression[int]) -> ColumnElement[int]:
    """A sum of cents as an integer: zero for no rows, never a Decimal."""
    return func.coalesce(func.sum(column), 0).cast(BigInteger)


COVERED_DAYS = 7
"""How many days after a month ends a covering statement is final without its successor."""


async def is_provisional(session: AsyncSession, key: str) -> bool:
    """Whether a card statement covering the month may still be missing.

    Each ICS account with a live statement (one whose batch is not voided) has a covering
    statement: its earliest live statement dated after the month's last day. The account is
    final when that statement is dated at least 7 days after the month's end or the next
    statement is stored, and the previous statement is stored (by month index, so December
    and the next January are neighbours) or this one opened at a balance
    of zero, which marks the account's first. An account with no covering statement is not
    final, so every doubt reads as provisional. An account with no live statement is ignored,
    and a month with no such account is never provisional. One query over the ICS accounts."""
    _, following = _month_bounds(key)
    last_day = following - timedelta(days=1)
    live = (
        select(
            Statement.account_id,
            Statement.month_index,
            Statement.statement_date,
            Statement.previous_balance_cents,
        )
        .join(ImportBatch, ImportBatch.id == Statement.import_batch_id)
        .where(ImportBatch.voided_at.is_(None))
        .cte("live")
    )
    covering = (
        select(live)
        .where(live.c.statement_date > last_day)
        .distinct(live.c.account_id)
        .order_by(live.c.account_id, live.c.statement_date, live.c.month_index)
        .cte("covering")
    )
    before, after = aliased(live), aliased(live)
    rows = (
        await session.execute(
            select(
                covering.c.statement_date,
                covering.c.previous_balance_cents,
                before.c.month_index.is_not(None),
                after.c.month_index.is_not(None),
            )
            .select_from(Account)
            .outerjoin(covering, covering.c.account_id == Account.id)
            .outerjoin(
                before,
                and_(
                    before.c.account_id == Account.id,
                    before.c.month_index == covering.c.month_index - 1,
                ),
            )
            .outerjoin(
                after,
                and_(
                    after.c.account_id == Account.id,
                    after.c.month_index == covering.c.month_index + 1,
                ),
            )
            .where(
                Account.bank_name == BankName.ICS,
                select(live.c.account_id).where(live.c.account_id == Account.id).exists(),
            )
        )
    ).all()
    for covered_on, previous_cents, has_before, has_after in rows:
        if covered_on is None:
            return True
        settled = (covered_on - last_day).days >= COVERED_DAYS or has_after
        continues = has_before or previous_cents == 0
        if not (settled and continues):
            return True
    return False


async def period_status(session: AsyncSession, key: str) -> BudgetStatus:
    """How a month stands: allocated, spent and variance per envelope, income and the rest.

    Figures are sums of splits, so a row split across envelopes counts in each. A row belongs
    to the month its `transacted_on` falls in. A split in a transfer-kind category, and every
    split of a row on either side of a transfer match except the match's gap split, is left
    out of every figure; the rows holding any such split are counted once in
    `excluded_transfer_rows`. Uncategorized is the
    rows with a remainder split, summed over those splits. Computed in SQL on every call, in
    any state."""
    period = await get_period(session, key)
    first_day, following = _month_bounds(period.period)
    last_day = following - timedelta(days=1)
    month = in_month(period.period)
    excluded = or_(
        (Category.kind == CategoryKind.TRANSFER).is_(True),
        and_(on_a_match(), not_(is_gap_split())),
    )
    cents = TransactionSplit.amount_cents
    source = TransactionSplit.__table__.join(
        Transaction.__table__, Transaction.id == TransactionSplit.transaction_id
    ).outerjoin(Category, Category.id == TransactionSplit.category_id)
    folded = (
        await session.execute(
            select(
                Category.id,
                Category.name,
                Category.kind,
                excluded.label("excluded"),
                _cents(cents),
                _cents(case((cents > 0, cents), else_=0)),
                _cents(case((cents < 0, -cents), else_=0)),
                func.array_agg(Transaction.id.distinct()),
            )
            .select_from(source)
            .where(month)
            .group_by(Category.id, Category.name, Category.kind, excluded)
        )
    ).all()

    excluded_ids: set[int] = set()
    loose_ids: set[int] = set()
    inflow = outflow = 0
    sums: list[tuple[int, str, CategoryKind, int]] = []
    for category_id, name, kind, is_excluded, total_cents, positive, negative, ids in folded:
        if is_excluded:
            excluded_ids.update(ids)
        elif category_id is None:
            loose_ids.update(ids)
            inflow += positive
            outflow += negative
        else:
            sums.append((category_id, name, kind, total_cents))
    loose = (len(loose_ids), inflow, outflow)
    excluded_rows = len(excluded_ids)
    allocations = (
        await session.execute(
            select(Category.id, Category.name, BudgetAllocation.allocated_cents)
            .join(Category, Category.id == BudgetAllocation.category_id)
            .where(BudgetAllocation.budget_period_id == period.id)
        )
    ).all()

    envelopes: dict[int, tuple[str, int, int]] = {
        category_id: (name, allocated, 0) for category_id, name, allocated in allocations
    }
    income_actual = 0
    for category_id, name, kind, amount in sums:
        if kind is CategoryKind.INCOME:
            income_actual += amount
        elif kind is CategoryKind.EXPENSE:
            envelopes[category_id] = (name, envelopes.get(category_id, (name, 0, 0))[1], -amount)
    total = await allocated_total(session, period)
    return BudgetStatus(
        period=period.period,
        state=period.state,
        income=IncomeStatus(
            expected_cents=period.expected_income_cents,
            actual_cents=income_actual,
            variance_cents=income_actual - period.expected_income_cents,
        ),
        envelopes=sorted(
            (
                EnvelopeStatus(
                    category_id=category_id,
                    name=name,
                    allocated_cents=allocated,
                    spent_cents=spent,
                    variance_cents=allocated - spent,
                )
                for category_id, (name, allocated, spent) in envelopes.items()
            ),
            key=lambda envelope: envelope.name,
        ),
        uncategorized=UncategorizedStatus(
            count=loose[0], inflow_cents=loose[1], outflow_cents=loose[2]
        ),
        excluded_transfer_rows=excluded_rows,
        allocated_total_cents=total,
        balanced=total == period.expected_income_cents,
        provisional=await is_provisional(session, period.period),
        unmatched_card_payments=[
            UnmatchedCardPayment(
                transaction_id=row.id,
                account_id=row.account_id,
                booked_on=row.booked_on,
                amount_cents=row.amount_cents,
            )
            for row in await unmatched_card_payments(
                session, transacted_between=(first_day, last_day)
            )
        ],
    )
