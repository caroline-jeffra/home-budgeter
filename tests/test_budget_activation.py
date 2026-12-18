"""Tests for activating a budget period."""

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import BudgetPeriod, PeriodState
from tests.error_helpers import details_of, error_of
from tests.factories import make_budget_allocation, make_budget_period

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def _states(session: AsyncSession) -> dict[str, PeriodState]:
    """Every period's state, read through a fresh query."""
    rows = await session.execute(
        select(BudgetPeriod.period, BudgetPeriod.state).execution_options(populate_existing=True)
    )
    return {period: state for period, state in rows}


async def _activate(client: AsyncClient, key: str) -> Response:
    """POSTs the activation of a period."""
    return await client.post(f"/budget-periods/{key}/activate", headers=AUTH)


async def _balanced(session: AsyncSession, key: str, **kwargs: object) -> BudgetPeriod:
    """A period whose one allocation equals its expected income."""
    period = await make_budget_period(session, period=key, expected_income_cents=10_000, **kwargs)
    await make_budget_allocation(session, period, allocated_cents=10_000)
    return period


async def test_the_first_activation_needs_no_earlier_period(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _balanced(session, "2026-05")

    response = await _activate(client, "2026-05")

    assert response.status_code == 200
    assert (response.json()["state"], response.json()["closed_periods"]) == ("active", [])
    assert response.json()["balanced"] is True
    assert await _states(session) == {"2026-05": PeriodState.ACTIVE}


async def test_activating_closes_the_active_month_and_an_earlier_planned_one(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-03", state=PeriodState.PLANNED)
    await make_budget_period(session, period="2026-04", state=PeriodState.ACTIVE)
    await make_budget_period(session, period="2026-02", state=PeriodState.CLOSED)
    await _balanced(session, "2026-05")
    await make_budget_period(session, period="2026-06", state=PeriodState.PLANNED)

    response = await _activate(client, "2026-05")

    assert response.status_code == 200
    assert response.json()["closed_periods"] == ["2026-03", "2026-04"]
    assert await _states(session) == {
        "2026-02": PeriodState.CLOSED,
        "2026-03": PeriodState.CLOSED,
        "2026-04": PeriodState.CLOSED,
        "2026-05": PeriodState.ACTIVE,
        "2026-06": PeriodState.PLANNED,
    }


async def test_an_unbalanced_period_is_refused_with_the_three_amounts_and_nothing_changes(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-04", state=PeriodState.ACTIVE)
    await make_budget_period(session, period="2026-03", state=PeriodState.PLANNED)
    period = await make_budget_period(session, period="2026-05", expected_income_cents=10_000)
    await make_budget_allocation(session, period, allocated_cents=9_000)

    response = await _activate(client, "2026-05")

    assert response.status_code == 422
    detail = details_of(response)
    assert error_of(response).code == "allocation_imbalance"
    assert (
        detail["expected_income_cents"],
        detail["allocated_cents"],
        detail["difference_cents"],
    ) == (10_000, 9_000, 1_000)
    assert await _states(session) == {
        "2026-03": PeriodState.PLANNED,
        "2026-04": PeriodState.ACTIVE,
        "2026-05": PeriodState.PLANNED,
    }


async def test_over_allocating_is_refused_with_a_negative_difference(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05", expected_income_cents=10_000)
    await make_budget_allocation(session, period, allocated_cents=12_500)

    response = await _activate(client, "2026-05")

    assert (response.status_code, details_of(response)["difference_cents"]) == (422, -2_500)


async def test_a_period_with_no_allocations_and_no_income_activates(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05", expected_income_cents=0)

    assert (await _activate(client, "2026-05")).status_code == 200


@pytest.mark.parametrize("state", [PeriodState.ACTIVE, PeriodState.CLOSED])
async def test_a_month_earlier_than_an_active_or_closed_one_is_409(
    client: AsyncClient, session: AsyncSession, state: PeriodState
) -> None:
    await make_budget_period(session, period="2026-06", state=state)
    await _balanced(session, "2026-05")

    response = await _activate(client, "2026-05")

    assert response.status_code == 409
    assert (await _states(session))["2026-05"] is PeriodState.PLANNED


@pytest.mark.parametrize("state", [PeriodState.ACTIVE, PeriodState.CLOSED])
async def test_a_period_that_is_not_planned_cannot_be_activated(
    client: AsyncClient, session: AsyncSession, state: PeriodState
) -> None:
    await _balanced(session, "2026-05", state=state)

    assert (await _activate(client, "2026-05")).status_code == 409


@pytest.mark.parametrize("target_first", [True, False])
async def test_activation_works_whichever_period_has_the_lower_id(
    client: AsyncClient, session: AsyncSession, target_first: bool
) -> None:
    if target_first:
        await _balanced(session, "2026-05")
        await make_budget_period(session, period="2026-04", state=PeriodState.ACTIVE)
    else:
        await make_budget_period(session, period="2026-04", state=PeriodState.ACTIVE)
        await _balanced(session, "2026-05")

    response = await _activate(client, "2026-05")

    assert (response.status_code, response.json()["closed_periods"]) == (200, ["2026-04"])
    assert await _states(session) == {
        "2026-04": PeriodState.CLOSED,
        "2026-05": PeriodState.ACTIVE,
    }


async def test_an_unknown_period_is_404_and_a_malformed_one_422(client: AsyncClient) -> None:
    assert (await _activate(client, "2030-01")).status_code == 404
    assert (await _activate(client, "2026-13")).status_code == 422


async def test_activation_requires_auth(client: AsyncClient) -> None:
    assert (await client.post("/budget-periods/2026-05/activate")).status_code == 401
