"""Budget periods: lookups, lifecycle rules and the totals a period reports."""

from fastapi import HTTPException, status
from sqlalchemy import BigInteger, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BudgetAllocation, BudgetPeriod, PeriodState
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
