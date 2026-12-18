"""Tests for the budget period endpoints."""

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import BudgetAllocation, BudgetPeriod, PeriodState
from tests.factories import make_budget_allocation, make_budget_period

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def _state(session: AsyncSession, key: str) -> BudgetPeriod:
    """The stored period, read back through a fresh query."""
    period = await session.scalar(
        select(BudgetPeriod)
        .where(BudgetPeriod.period == key)
        .execution_options(populate_existing=True)
    )
    assert period is not None
    return period


async def test_a_period_round_trips_through_create_read_update_and_delete(
    client: AsyncClient,
) -> None:
    created = await client.post(
        "/budget-periods",
        json={"period": "2026-05", "expected_income_cents": 300_000},
        headers=AUTH,
    )
    assert created.status_code == 201
    assert created.json() == {
        "id": created.json()["id"],
        "period": "2026-05",
        "state": "planned",
        "expected_income_cents": 300_000,
        "allocations": [],
        "allocated_total_cents": 0,
        "balanced": False,
    }

    read = await client.get("/budget-periods/2026-05", headers=AUTH)
    changed = await client.patch(
        "/budget-periods/2026-05", json={"expected_income_cents": 0}, headers=AUTH
    )
    deleted = await client.delete("/budget-periods/2026-05", headers=AUTH)
    gone = await client.get("/budget-periods/2026-05", headers=AUTH)

    assert read.json() == created.json()
    assert (changed.status_code, changed.json()["expected_income_cents"]) == (200, 0)
    assert changed.json()["balanced"] is True
    assert (deleted.status_code, gone.status_code) == (204, 404)


async def test_expected_income_defaults_to_zero(client: AsyncClient) -> None:
    created = await client.post("/budget-periods", json={"period": "2026-05"}, headers=AUTH)

    assert (created.status_code, created.json()["expected_income_cents"]) == (201, 0)


async def test_periods_list_earliest_month_first(
    client: AsyncClient, session: AsyncSession
) -> None:
    for key in ("2026-07", "2026-05", "2026-06"):
        await make_budget_period(session, period=key)

    listed = await client.get("/budget-periods", headers=AUTH)

    assert listed.status_code == 200
    assert [p["period"] for p in listed.json()] == ["2026-05", "2026-06", "2026-07"]
    assert set(listed.json()[0]) == {"id", "period", "state", "expected_income_cents"}


async def test_reading_a_period_carries_its_allocations_and_whether_it_balances(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05", expected_income_cents=30_000)
    first = await make_budget_allocation(session, period, allocated_cents=10_000)
    second = await make_budget_allocation(session, period, allocated_cents=15_000)

    unbalanced = await client.get("/budget-periods/2026-05", headers=AUTH)
    await make_budget_allocation(session, period, allocated_cents=5_000)
    balanced = await client.get("/budget-periods/2026-05", headers=AUTH)

    assert unbalanced.json()["allocations"] == [
        {"category_id": first.category_id, "allocated_cents": 10_000},
        {"category_id": second.category_id, "allocated_cents": 15_000},
    ]
    assert (unbalanced.json()["allocated_total_cents"], unbalanced.json()["balanced"]) == (
        25_000,
        False,
    )
    assert (balanced.json()["allocated_total_cents"], balanced.json()["balanced"]) == (
        30_000,
        True,
    )


async def test_a_duplicate_period_is_409(client: AsyncClient) -> None:
    await client.post("/budget-periods", json={"period": "2026-05"}, headers=AUTH)

    again = await client.post("/budget-periods", json={"period": "2026-05"}, headers=AUTH)

    assert again.status_code == 409


@pytest.mark.parametrize("key", ["2026-13", "2026-00", "2026-5", "May", "2026-05-01"])
async def test_a_malformed_period_is_422_in_the_path_and_the_body(
    client: AsyncClient, key: str
) -> None:
    assert (
        await client.post("/budget-periods", json={"period": key}, headers=AUTH)
    ).status_code == 422
    assert (await client.get(f"/budget-periods/{key}", headers=AUTH)).status_code == 422
    patch = await client.patch(
        f"/budget-periods/{key}", json={"expected_income_cents": 1}, headers=AUTH
    )
    assert patch.status_code == 422
    assert (await client.delete(f"/budget-periods/{key}", headers=AUTH)).status_code == 422


async def test_a_well_formed_unknown_period_is_404(client: AsyncClient) -> None:
    assert (await client.get("/budget-periods/2030-01", headers=AUTH)).status_code == 404
    patch = await client.patch(
        "/budget-periods/2030-01", json={"expected_income_cents": 1}, headers=AUTH
    )
    assert patch.status_code == 404
    assert (await client.delete("/budget-periods/2030-01", headers=AUTH)).status_code == 404


async def test_a_negative_income_is_422_on_an_open_period_and_on_create(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05", state=PeriodState.ACTIVE)

    created = await client.post(
        "/budget-periods", json={"period": "2026-06", "expected_income_cents": -1}, headers=AUTH
    )
    patched = await client.patch(
        "/budget-periods/2026-05", json={"expected_income_cents": -1}, headers=AUTH
    )

    assert (created.status_code, patched.status_code) == (422, 422)
    assert (await session.scalar(select(func.count()).select_from(BudgetPeriod))) == 1


async def test_a_closed_period_refuses_a_change_even_with_a_negative_amount(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(
        session, period="2026-05", state=PeriodState.CLOSED, expected_income_cents=100
    )

    fine = await client.patch(
        "/budget-periods/2026-05", json={"expected_income_cents": 5}, headers=AUTH
    )
    negative = await client.patch(
        "/budget-periods/2026-05", json={"expected_income_cents": -5}, headers=AUTH
    )

    assert (fine.status_code, negative.status_code) == (409, 409)
    assert (await _state(session, "2026-05")).expected_income_cents == 100


async def test_an_active_period_can_change_its_income_and_become_unbalanced(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(
        session, period="2026-05", state=PeriodState.ACTIVE, expected_income_cents=10_000
    )
    await make_budget_allocation(session, period, allocated_cents=10_000)

    patched = await client.patch(
        "/budget-periods/2026-05", json={"expected_income_cents": 12_000}, headers=AUTH
    )

    assert (patched.status_code, patched.json()["balanced"]) == (200, False)
    assert (await _state(session, "2026-05")).expected_income_cents == 12_000


@pytest.mark.parametrize("state", [PeriodState.ACTIVE, PeriodState.CLOSED])
async def test_only_a_planned_period_can_be_deleted(
    client: AsyncClient, session: AsyncSession, state: PeriodState
) -> None:
    await make_budget_period(session, period="2026-05", state=state)

    deleted = await client.delete("/budget-periods/2026-05", headers=AUTH)

    assert deleted.status_code == 409
    assert (await _state(session, "2026-05")).state is state


async def test_deleting_a_planned_period_deletes_its_allocations(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05")
    await make_budget_allocation(session, period)

    deleted = await client.delete("/budget-periods/2026-05", headers=AUTH)

    assert deleted.status_code == 204
    assert await session.scalar(select(func.count()).select_from(BudgetAllocation)) == 0


async def test_period_endpoints_require_auth(client: AsyncClient) -> None:
    assert (await client.post("/budget-periods", json={"period": "2026-05"})).status_code == 401
    assert (await client.get("/budget-periods")).status_code == 401
    assert (await client.get("/budget-periods/2026-05")).status_code == 401
    assert (await client.patch("/budget-periods/2026-05", json={})).status_code == 401
    assert (await client.delete("/budget-periods/2026-05")).status_code == 401
