"""Tests for the budget schema: allocations, period format and income, one active period."""

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BudgetAllocation, BudgetPeriod, PeriodState
from tests.factories import make_budget_allocation, make_budget_period, make_category


async def test_an_allocation_is_unique_per_period_and_category(session: AsyncSession) -> None:
    period = await make_budget_period(session, period="2026-05")
    category = await make_category(session)
    await make_budget_allocation(session, period, category)

    with pytest.raises(IntegrityError, match="uq_budget_allocations_budget_period_id"):
        await make_budget_allocation(session, period, category)


async def test_the_same_category_can_be_allocated_in_two_periods(session: AsyncSession) -> None:
    category = await make_category(session)
    first = await make_budget_period(session, period="2026-05")
    second = await make_budget_period(session, period="2026-06")

    await make_budget_allocation(session, first, category)
    await make_budget_allocation(session, second, category)


async def test_an_allocation_cannot_be_negative(session: AsyncSession) -> None:
    with pytest.raises(IntegrityError, match="allocated_non_negative"):
        await make_budget_allocation(session, allocated_cents=-1)


async def test_a_zero_allocation_is_allowed(session: AsyncSession) -> None:
    allocation = await make_budget_allocation(session, allocated_cents=0)

    assert allocation.allocated_cents == 0


@pytest.mark.parametrize(
    "period", ["2026-13", "2026-00", "2026-1", "26-01", "2026-01-01", "٢٠٢٦-٠١", "2026/01", ""]
)
async def test_a_malformed_period_key_is_refused(session: AsyncSession, period: str) -> None:
    with pytest.raises(IntegrityError, match="period_format"):
        await make_budget_period(session, period=period)


@pytest.mark.parametrize("period", ["2026-01", "2026-09", "2026-10", "2026-12"])
async def test_a_well_formed_period_key_is_accepted(session: AsyncSession, period: str) -> None:
    created = await make_budget_period(session, period=period)

    assert created.period == period


async def test_expected_income_cannot_be_negative(session: AsyncSession) -> None:
    with pytest.raises(IntegrityError, match="expected_income_non_negative"):
        await make_budget_period(session, period="2026-05", expected_income_cents=-1)


async def test_two_periods_cannot_both_be_active(session: AsyncSession) -> None:
    await make_budget_period(session, period="2026-05", state=PeriodState.ACTIVE)

    with pytest.raises(IntegrityError, match="uq_budget_periods_one_active"):
        await make_budget_period(session, period="2026-06", state=PeriodState.ACTIVE)


async def test_many_planned_and_closed_periods_can_sit_beside_one_active(
    session: AsyncSession,
) -> None:
    await make_budget_period(session, period="2026-01", state=PeriodState.CLOSED)
    await make_budget_period(session, period="2026-02", state=PeriodState.CLOSED)
    await make_budget_period(session, period="2026-03", state=PeriodState.ACTIVE)
    await make_budget_period(session, period="2026-04", state=PeriodState.PLANNED)
    await make_budget_period(session, period="2026-05", state=PeriodState.PLANNED)


async def test_deleting_a_period_deletes_its_allocations(session: AsyncSession) -> None:
    period = await make_budget_period(session, period="2026-05")
    await make_budget_allocation(session, period)
    await make_budget_allocation(session, period)

    await session.execute(delete(BudgetPeriod).where(BudgetPeriod.id == period.id))

    remaining = await session.scalar(select(func.count()).select_from(BudgetAllocation))
    assert remaining == 0
