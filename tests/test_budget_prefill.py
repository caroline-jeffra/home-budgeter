"""Tests for the recurring pre-fill when a budget period is created."""

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import CategoryKind
from tests.factories import make_budget_allocation, make_budget_period, make_category

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def _create(client: AsyncClient, key: str, income: int = 0) -> dict[str, object]:
    """Creates a period over HTTP, asserts a 201 and returns the body."""
    response = await client.post(
        "/budget-periods", json={"period": key, "expected_income_cents": income}, headers=AUTH
    )
    assert response.status_code == 201
    body: dict[str, object] = response.json()
    return body


def _amounts(body: dict[str, object]) -> dict[int, int]:
    """The allocations in a period body as category id to cents."""
    allocations = body["allocations"]
    assert isinstance(allocations, list)
    return {a["category_id"]: a["allocated_cents"] for a in allocations}


async def test_a_new_period_copies_recurring_expense_allocations_but_not_income(
    client: AsyncClient, session: AsyncSession
) -> None:
    earlier = await make_budget_period(session, period="2026-04", expected_income_cents=50_000)
    rent = await make_category(session, is_recurring=True)
    await make_budget_allocation(session, earlier, rent, allocated_cents=40_000)

    body = await _create(client, "2026-05")

    assert _amounts(body) == {rent.id: 40_000}
    assert body["expected_income_cents"] == 0
    assert (body["allocated_total_cents"], body["balanced"]) == (40_000, False)


async def test_the_copy_comes_from_the_latest_earlier_period_that_has_allocations(
    client: AsyncClient, session: AsyncSession
) -> None:
    older = await make_budget_period(session, period="2026-03")
    await make_budget_period(session, period="2026-04")
    later = await make_budget_period(session, period="2026-07")
    rent = await make_category(session, is_recurring=True)
    gym = await make_category(session, is_recurring=True)
    await make_budget_allocation(session, older, rent, allocated_cents=1_000)
    await make_budget_allocation(session, later, rent, allocated_cents=9_999)

    body = await _create(client, "2026-05")

    assert _amounts(body) == {rent.id: 1_000}
    assert gym.id not in _amounts(body)


async def test_the_recurring_flag_is_judged_when_the_period_is_created(
    client: AsyncClient, session: AsyncSession
) -> None:
    earlier = await make_budget_period(session, period="2026-04")
    dropped = await make_category(session, is_recurring=True)
    adopted = await make_category(session, is_recurring=False)
    await make_budget_allocation(session, earlier, dropped, allocated_cents=100)
    await make_budget_allocation(session, earlier, adopted, allocated_cents=200)
    dropped.is_recurring = False
    adopted.is_recurring = True
    await session.flush()

    body = await _create(client, "2026-05")

    assert _amounts(body) == {adopted.id: 200}


async def test_non_recurring_and_non_expense_categories_are_not_copied(
    client: AsyncClient, session: AsyncSession
) -> None:
    earlier = await make_budget_period(session, period="2026-04")
    one_off = await make_category(session, is_recurring=False)
    income = await make_category(session, is_recurring=True, kind=CategoryKind.INCOME)
    transfer = await make_category(session, is_recurring=True, kind=CategoryKind.TRANSFER)
    for category in (one_off, income, transfer):
        await make_budget_allocation(session, earlier, category)

    body = await _create(client, "2026-05")

    assert body["allocations"] == []


async def test_no_earlier_allocations_means_no_prefill(
    client: AsyncClient, session: AsyncSession
) -> None:
    later = await make_budget_period(session, period="2026-09")
    rent = await make_category(session, is_recurring=True)
    await make_budget_allocation(session, later, rent)
    await make_budget_period(session, period="2026-02")

    body = await _create(client, "2026-05")

    assert body["allocations"] == []


async def test_a_prefilled_period_reads_back_the_same_allocations(
    client: AsyncClient, session: AsyncSession
) -> None:
    earlier = await make_budget_period(session, period="2026-04")
    rent = await make_category(session, is_recurring=True)
    await make_budget_allocation(session, earlier, rent, allocated_cents=40_000)
    await _create(client, "2026-05")

    read = await client.get("/budget-periods/2026-05", headers=AUTH)

    assert _amounts(read.json()) == {rent.id: 40_000}
