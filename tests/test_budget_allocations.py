"""Tests for the allocation endpoints."""

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import BudgetAllocation, CategoryKind, PeriodState
from tests.factories import make_budget_allocation, make_budget_period, make_category

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def _stored(session: AsyncSession) -> dict[tuple[int, int], int]:
    """Every allocation as (period id, category id) to cents, read through a fresh query."""
    rows = await session.execute(
        select(
            BudgetAllocation.budget_period_id,
            BudgetAllocation.category_id,
            BudgetAllocation.allocated_cents,
        ).execution_options(populate_existing=True)
    )
    return {(period_id, category_id): cents for period_id, category_id, cents in rows}


async def _put(client: AsyncClient, key: str, category_id: int, cents: int) -> int:
    """PUTs an allocation and returns the status code."""
    response = await client.put(
        f"/budget-periods/{key}/allocations/{category_id}",
        json={"allocated_cents": cents},
        headers=AUTH,
    )
    return response.status_code


async def test_putting_sets_then_changes_an_allocation(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05")
    category = await make_category(session)
    url = f"/budget-periods/2026-05/allocations/{category.id}"

    first = await client.put(url, json={"allocated_cents": 5_000}, headers=AUTH)
    second = await client.put(url, json={"allocated_cents": 7_500}, headers=AUTH)
    zero = await client.put(url, json={"allocated_cents": 0}, headers=AUTH)

    assert first.status_code == second.status_code == zero.status_code == 200
    assert first.json() == {"category_id": category.id, "allocated_cents": 5_000}
    assert second.json()["allocated_cents"] == 7_500
    assert await _stored(session) == {(period.id, category.id): 0}


async def test_an_allocation_is_visible_on_the_period(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05", expected_income_cents=5_000)
    category = await make_category(session)
    await _put(client, "2026-05", category.id, 5_000)

    read = await client.get("/budget-periods/2026-05", headers=AUTH)

    assert read.json()["allocations"] == [{"category_id": category.id, "allocated_cents": 5_000}]
    assert read.json()["balanced"] is True


async def test_an_active_period_can_still_be_allocated(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05", state=PeriodState.ACTIVE)
    category = await make_category(session)

    assert await _put(client, "2026-05", category.id, 100) == 200


async def test_deleting_removes_an_allocation_and_a_second_delete_is_404(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05")
    kept = await make_budget_allocation(session, period)
    removed = await make_budget_allocation(session, period)
    url = f"/budget-periods/2026-05/allocations/{removed.category_id}"

    first = await client.delete(url, headers=AUTH)
    second = await client.delete(url, headers=AUTH)

    assert (first.status_code, second.status_code) == (204, 404)
    assert list(await _stored(session)) == [(period.id, kept.category_id)]


async def test_removing_a_missing_allocation_is_404_even_in_a_closed_period(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05", state=PeriodState.CLOSED)
    category = await make_category(session)

    response = await client.delete(
        f"/budget-periods/2026-05/allocations/{category.id}", headers=AUTH
    )

    assert response.status_code == 404


async def test_a_non_expense_category_is_422(client: AsyncClient, session: AsyncSession) -> None:
    await make_budget_period(session, period="2026-05")
    income = await make_category(session, kind=CategoryKind.INCOME)
    transfer = await make_category(session, kind=CategoryKind.TRANSFER)

    assert await _put(client, "2026-05", income.id, 100) == 422
    assert await _put(client, "2026-05", transfer.id, 100) == 422
    assert await _stored(session) == {}


async def test_a_negative_amount_is_422_on_an_open_period(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    category = await make_category(session)

    assert await _put(client, "2026-05", category.id, -1) == 422
    assert await _stored(session) == {}


async def test_an_unknown_period_or_category_is_404(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    category = await make_category(session)

    assert await _put(client, "2030-01", category.id, 100) == 404
    assert await _put(client, "2026-05", 999_999, 100) == 404
    assert (
        await client.delete("/budget-periods/2030-01/allocations/1", headers=AUTH)
    ).status_code == 404


async def test_a_closed_period_is_409_before_the_kind_or_the_amount_is_judged(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05", state=PeriodState.CLOSED)
    existing = await make_budget_allocation(session, period, allocated_cents=100)
    income = await make_category(session, kind=CategoryKind.INCOME)
    plain = await make_category(session)

    assert await _put(client, "2026-05", plain.id, 100) == 409
    assert await _put(client, "2026-05", income.id, 100) == 409
    assert await _put(client, "2026-05", plain.id, -1) == 409
    delete = await client.delete(
        f"/budget-periods/2026-05/allocations/{existing.category_id}", headers=AUTH
    )
    assert delete.status_code == 409
    assert await _stored(session) == {(period.id, existing.category_id): 100}


async def test_an_unknown_category_is_404_even_in_a_closed_period(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05", state=PeriodState.CLOSED)

    assert await _put(client, "2026-05", 999_999, 100) == 404


@pytest.mark.parametrize("key", ["2026-13", "May"])
async def test_a_malformed_period_is_422(client: AsyncClient, key: str) -> None:
    assert await _put(client, key, 1, 100) == 422
    assert (
        await client.delete(f"/budget-periods/{key}/allocations/1", headers=AUTH)
    ).status_code == 422


async def test_allocation_endpoints_require_auth(client: AsyncClient) -> None:
    assert (
        await client.put("/budget-periods/2026-05/allocations/1", json={"allocated_cents": 1})
    ).status_code == 401
    assert (await client.delete("/budget-periods/2026-05/allocations/1")).status_code == 401
