"""Budget periods: lookups, lifecycle rules and the totals a period reports."""

from fastapi import HTTPException, status
from sqlalchemy import BigInteger, Integer, delete, func, insert, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BudgetAllocation, BudgetPeriod, Category, CategoryKind, PeriodState
from app.schemas import AllocationRead, BudgetPeriodActivated, BudgetPeriodDetail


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
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No budget period {key}")
    return period


def require_open(period: BudgetPeriod) -> None:
    """Refuse a change to a closed period with a 409; planned and active periods may change."""
    if period.state is PeriodState.CLOSED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Budget period {period.period} is closed",
        )


def require_non_negative(amount_cents: int) -> None:
    """Refuse a negative amount with a 422."""
    if amount_cents < 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Amounts cannot be negative",
        )


async def prefill_allocations(session: AsyncSession, period: BudgetPeriod) -> int:
    """Copy allocations into a new period from the latest earlier period that has any.

    Only categories that are recurring and expense-kind at this moment are copied, so a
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
    closed period 409, a category that is not an expense 422, a negative amount 422."""
    period = await get_period(session, key, lock=True)
    category = await session.get(Category, category_id)
    if category is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No category with id {category_id}"
        )
    require_open(period)
    if category.kind is not CategoryKind.EXPENSE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "Only expense categories can be allocated; "
                f"{category.name} is {category.kind.value}"
            ),
        )
    require_non_negative(allocated_cents)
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
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Budget period {key} has no allocation for category {category_id}",
        )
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
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No budget period {key}")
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
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Budget period {key} is {target.state.value}; only a planned one can be activated"
            ),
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
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Budget period {later} is already active or closed, and is later than {key}",
        )
    allocated = await allocated_total(session, target)
    if allocated != target.expected_income_cents:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "message": "Allocations must sum exactly to the expected income",
                "expected_income_cents": target.expected_income_cents,
                "allocated_cents": allocated,
                "difference_cents": target.expected_income_cents - allocated,
            },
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
