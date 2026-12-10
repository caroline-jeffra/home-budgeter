"""Tests for the fixes that followed the Phase 3 review."""

from types import SimpleNamespace
from typing import cast

import pytest
from fastapi.requests import Request
from httpx import AsyncClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.main import lock_timeout_is_a_conflict
from app.models import CategorizedBy
from app.rules import apply_rules
from tests.factories import (
    make_account,
    make_budget_period,
    make_category,
    make_rule,
    make_transaction,
)

AUTH = {"Authorization": f"Bearer {settings.api_token}"}
TOO_BIG_ID = 2**31
TOO_MANY_CENTS = 2**63


async def test_a_manual_transaction_stores_a_normalized_description(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)

    created = await client.post(
        "/transactions",
        json={
            "account_id": account.id,
            "booked_on": "2026-02-01",
            "amount_cents": -500,
            "description": "ALBERT HEIJN 1234",
        },
        headers=AUTH,
    )

    assert (created.json()["description"], created.json()["raw_description"]) == (
        "albert heijn",
        "ALBERT HEIJN 1234",
    )


async def test_a_rule_learned_from_a_manual_transaction_matches_imported_rows(
    client: AsyncClient, session: AsyncSession
) -> None:
    """The learned token is the normalized text, the same form imported rows are stored in."""
    account = await make_account(session)
    category = await make_category(session)
    imported = await make_transaction(session, account, description="albert heijn")
    created = await client.post(
        "/transactions",
        json={
            "account_id": account.id,
            "booked_on": "2026-02-01",
            "amount_cents": -500,
            "description": "Albert Heijn 1234",
        },
        headers=AUTH,
    )

    response = await client.patch(
        f"/transactions/{created.json()['id']}/category",
        json={"category_id": category.id},
        headers=AUTH,
    )

    assert response.json()["also_categorized"] == 1
    await session.refresh(imported)
    assert imported.category_id == category.id


async def test_a_category_cleared_by_hand_is_left_alone_by_the_rules(
    client: AsyncClient, session: AsyncSession
) -> None:
    rule = await make_rule(session, match_token="albert heijn")
    row = await make_transaction(
        session,
        description="albert heijn",
        category_id=rule.category_id,
        categorized_by=CategorizedBy.RULE,
    )
    untouched = await make_transaction(session, description="albert heijn")

    await client.patch(f"/transactions/{row.id}/category", json={"category_id": None}, headers=AUTH)
    applied = await client.post("/category-rules/apply", headers=AUTH)

    assert applied.json() == {"categorized": 1}
    await session.refresh(row)
    await session.refresh(untouched)
    assert (row.category_id, untouched.category_id) == (None, rule.category_id)


async def test_a_cleared_row_can_be_categorized_by_hand_again(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(session, categorized_by=CategorizedBy.MANUAL)

    response = await client.patch(
        f"/transactions/{row.id}/category",
        json={"category_id": category.id, "learn": False},
        headers=AUTH,
    )

    assert response.json()["category_id"] == category.id


async def test_rules_still_categorize_rows_nobody_has_decided(session: AsyncSession) -> None:
    rule = await make_rule(session, match_token="jumbo")
    row = await make_transaction(session, description="jumbo")

    assert await apply_rules(session) == 1
    assert row.category_id == rule.category_id


@pytest.mark.parametrize("period", ["0000-01", "1899-12", "2200-01", "9999-12"])
async def test_a_period_outside_the_supported_years_is_422(
    client: AsyncClient, period: str
) -> None:
    created = await client.post("/budget-periods", json={"period": period}, headers=AUTH)
    status = await client.get(f"/budget-periods/{period}/status", headers=AUTH)

    assert (created.status_code, status.status_code) == (422, 422)


async def test_the_last_supported_month_has_a_status(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2199-12")

    status = await client.get("/budget-periods/2199-12/status", headers=AUTH)

    assert status.status_code == 200


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"/accounts/{TOO_BIG_ID}/cards"),
        ("GET", f"/accounts/{TOO_BIG_ID}/reconciliation"),
        ("DELETE", f"/category-rules/{TOO_BIG_ID}"),
        ("GET", f"/transactions?account_id={TOO_BIG_ID}"),
        ("DELETE", f"/budget-periods/2026-01/allocations/{TOO_BIG_ID}"),
        ("GET", "/accounts/0/cards"),
    ],
)
async def test_an_id_no_row_can_have_is_422(client: AsyncClient, method: str, path: str) -> None:
    response = await client.request(method, path, headers=AUTH)

    assert response.status_code == 422


async def test_ids_and_amounts_beyond_the_database_range_are_422(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    category = await make_category(session)
    await make_budget_period(session, period="2026-01")
    transaction = {"account_id": account.id, "booked_on": "2026-02-01", "description": "x"}

    responses = [
        await client.post(
            "/transactions", json={**transaction, "amount_cents": TOO_MANY_CENTS}, headers=AUTH
        ),
        await client.post(
            "/transactions",
            json={**transaction, "amount_cents": -1, "category_id": TOO_BIG_ID},
            headers=AUTH,
        ),
        await client.post(
            "/budget-periods",
            json={"period": "2026-02", "expected_income_cents": TOO_MANY_CENTS},
            headers=AUTH,
        ),
        await client.put(
            f"/budget-periods/2026-01/allocations/{category.id}",
            json={"allocated_cents": TOO_MANY_CENTS},
            headers=AUTH,
        ),
        await client.post(
            "/category-rules",
            json={"category_id": TOO_BIG_ID, "match_token": "jumbo"},
            headers=AUTH,
        ),
        await client.patch(
            f"/transactions/{TOO_BIG_ID}/category", json={"category_id": None}, headers=AUTH
        ),
    ]

    assert [response.status_code for response in responses] == [422] * 6


def _operational_error(sqlstate: str) -> OperationalError:
    """A database error carrying `sqlstate`, as the driver raises it."""
    return OperationalError("SELECT 1", {}, cast(BaseException, SimpleNamespace(sqlstate=sqlstate)))


async def test_a_lock_timeout_is_a_409() -> None:
    response = await lock_timeout_is_a_conflict(cast(Request, None), _operational_error("55P03"))

    assert response.status_code == 409


async def test_a_deadlock_is_a_409() -> None:
    response = await lock_timeout_is_a_conflict(cast(Request, None), _operational_error("40P01"))

    assert response.status_code == 409


async def test_other_database_errors_are_not_swallowed() -> None:
    error = _operational_error("57014")

    with pytest.raises(OperationalError):
        await lock_timeout_is_a_conflict(cast(Request, None), error)
