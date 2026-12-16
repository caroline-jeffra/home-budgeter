"""Tests for what a deactivated category refuses and what it keeps."""

from datetime import date
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Category, CategoryKind, PeriodState
from tests.error_helpers import details_of, error_of
from tests.factories import (
    make_account,
    make_budget_allocation,
    make_budget_period,
    make_category,
    make_split,
    make_transaction,
)

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def _deactivate(client: AsyncClient, category: Category) -> None:
    response = await client.patch(
        f"/categories/{category.id}", json={"archived": True}, headers=AUTH
    )
    assert response.status_code == 200


async def _put_allocation(client: AsyncClient, period: str, category_id: int) -> Response:
    return await client.put(
        f"/budget-periods/{period}/allocations/{category_id}",
        json={"allocated_cents": 5_000},
        headers=AUTH,
    )


async def test_categorizing_into_a_deactivated_category_is_409_naming_it(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session, name="Retired")
    row = await make_transaction(session)
    await _deactivate(client, category)

    response = await client.patch(
        f"/transactions/{row.id}/category", json={"category_id": category.id}, headers=AUTH
    )

    assert response.status_code == 409
    assert "Retired" in error_of(response).message
    await session.refresh(row)
    assert row.category_id is None


async def test_a_rule_for_a_deactivated_category_is_409_naming_it(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session, name="Retired")
    await _deactivate(client, category)

    response = await client.post(
        "/category-rules",
        json={"category_id": category.id, "match_token": "albert heijn"},
        headers=AUTH,
    )

    assert response.status_code == 409
    assert "Retired" in error_of(response).message


async def test_an_allocation_for_a_deactivated_category_is_409_naming_it(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    category = await make_category(session, name="Retired")
    await _deactivate(client, category)

    response = await _put_allocation(client, "2026-05", category.id)

    assert response.status_code == 409
    assert "Retired" in error_of(response).message


async def test_a_closed_period_answers_before_the_deactivated_category(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05", state=PeriodState.CLOSED)
    category = await make_category(session)
    await _deactivate(client, category)

    response = await _put_allocation(client, "2026-05", category.id)

    assert response.status_code == 409
    assert "closed" in error_of(response).message


async def test_an_unknown_category_is_still_404_on_allocation(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")

    assert (await _put_allocation(client, "2026-05", 999_999)).status_code == 404


async def test_deactivated_check_comes_before_the_non_expense_422(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    income = await make_category(session, kind=CategoryKind.INCOME)
    await _deactivate(client, income)

    assert (await _put_allocation(client, "2026-05", income.id)).status_code == 409


async def test_clearing_a_row_in_a_deactivated_category_is_allowed(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(session, category_id=category.id)
    await make_split(session, row, category_id=category.id)
    await _deactivate(client, category)

    response = await client.patch(
        f"/transactions/{row.id}/category", json={"category_id": None}, headers=AUTH
    )

    assert response.status_code == 200
    assert response.json()["category_id"] is None


async def test_an_existing_allocation_of_a_deactivated_category_can_be_removed(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05")
    category = await make_category(session)
    await make_budget_allocation(session, period, category)
    await _deactivate(client, category)

    response = await client.delete(
        f"/budget-periods/2026-05/allocations/{category.id}", headers=AUTH
    )

    assert response.status_code == 204


async def _status(client: AsyncClient) -> dict[str, Any]:
    response = await client.get("/budget-periods/2026-05/status", headers=AUTH)
    body: dict[str, Any] = response.json()
    return body


async def test_deactivating_leaves_a_months_status_unchanged(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05", expected_income_cents=20_000)
    groceries = await make_category(session, name="Groceries")
    await make_budget_allocation(session, period, groceries, allocated_cents=20_000)
    await make_transaction(
        session, booked_on=date(2026, 5, 10), amount_cents=-7_500, category_id=groceries.id
    )
    expected_envelopes = [
        {
            "category_id": groceries.id,
            "name": "Groceries",
            "allocated_cents": 20_000,
            "spent_cents": 7_500,
            "variance_cents": 12_500,
        }
    ]

    assert (await _status(client))["envelopes"] == expected_envelopes
    await _deactivate(client, groceries)
    after = await _status(client)

    assert after["envelopes"] == expected_envelopes
    assert after["allocated_total_cents"] == 20_000


def _new_transaction(account_id: int, category_id: int) -> dict[str, object]:
    return {
        "account_id": account_id,
        "booked_on": "2026-05-10",
        "amount_cents": -1_000,
        "description": "Coffee",
        "category_id": category_id,
    }


async def test_creating_a_transaction_in_a_deactivated_category_is_409(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    category = await make_category(session, name="Retired")
    await _deactivate(client, category)

    response = await client.post(
        "/transactions", json=_new_transaction(account.id, category.id), headers=AUTH
    )

    assert response.status_code == 409
    assert "Retired" in error_of(response).message


async def test_creating_a_transaction_in_an_unknown_category_is_an_unknown_reference(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)

    response = await client.post(
        "/transactions", json=_new_transaction(account.id, 999_999), headers=AUTH
    )

    assert (response.status_code, error_of(response).code) == (422, "unknown_reference")
    assert details_of(response)[0]["loc"] == ["body", "category_id"]


async def test_a_refused_idempotent_create_can_succeed_after_reactivation(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    category = await make_category(session)
    await _deactivate(client, category)
    category_id = category.id
    body = _new_transaction(account.id, category_id)
    key = {**AUTH, "Idempotency-Key": "coffee-1"}

    refused = await client.post("/transactions", json=body, headers=key)
    await client.patch(f"/categories/{category_id}", json={"archived": False}, headers=AUTH)
    retried = await client.post("/transactions", json=body, headers=key)

    assert (refused.status_code, retried.status_code) == (409, 201)


async def test_a_new_month_copies_an_active_recurring_allocation_but_not_a_deactivated_one(
    client: AsyncClient, session: AsyncSession
) -> None:
    earlier = await make_budget_period(session, period="2026-04")
    kept = await make_category(session, is_recurring=True)
    retired = await make_category(session, is_recurring=True)
    await make_budget_allocation(session, earlier, kept, allocated_cents=40_000)
    await make_budget_allocation(session, earlier, retired, allocated_cents=9_000)
    await _deactivate(client, retired)

    created = await client.post(
        "/budget-periods", json={"period": "2026-05", "expected_income_cents": 0}, headers=AUTH
    )

    assert created.status_code == 201
    assert {a["category_id"]: a["allocated_cents"] for a in created.json()["allocations"]} == {
        kept.id: 40_000
    }
