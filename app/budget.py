"""Budget periods: lookups, lifecycle rules and the totals a period reports."""

from fastapi import HTTPException, status
from sqlalchemy import BigInteger, Integer, func, insert, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BudgetAllocation, BudgetPeriod, Category, CategoryKind, PeriodState
from app.schemas import AllocationRead, BudgetPeriodDetail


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
