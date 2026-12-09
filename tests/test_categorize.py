"""Tests for category kinds and categorizing a transaction by hand."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import CategorizedBy, CategoryKind
from tests.factories import make_category, make_split, make_transaction

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def test_a_category_is_an_expense_unless_told_otherwise(client: AsyncClient) -> None:
    plain = await client.post("/categories", json={"name": "Groceries"}, headers=AUTH)
    income = await client.post(
        "/categories", json={"name": "Salary", "kind": "income"}, headers=AUTH
    )

    assert (plain.json()["kind"], income.json()["kind"]) == ("expense", "income")


async def test_an_unknown_category_kind_is_422(client: AsyncClient) -> None:
    response = await client.post(
        "/categories", json={"name": "Odd", "kind": "savings"}, headers=AUTH
    )

    assert response.status_code == 422


async def test_categorizing_sets_the_category_by_hand(
    client: AsyncClient, session: AsyncSession
) -> None:
    row = await make_transaction(session)
    category = await make_category(session)

    response = await client.patch(
        f"/transactions/{row.id}/category", json={"category_id": category.id}, headers=AUTH
    )

    assert response.status_code == 200
    assert (response.json()["category_id"], response.json()["categorized_by"]) == (
        category.id,
        "manual",
    )


async def test_categorizing_moves_the_full_amount_split_too(
    client: AsyncClient, session: AsyncSession
) -> None:
    row = await make_transaction(session)
    split = await make_split(session, row)
    category = await make_category(session)

    await client.patch(
        f"/transactions/{row.id}/category", json={"category_id": category.id}, headers=AUTH
    )

    await session.refresh(split)
    assert split.category_id == category.id


async def test_clearing_a_category_clears_how_it_was_set(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(
        session, category_id=category.id, categorized_by=CategorizedBy.RULE
    )

    response = await client.patch(
        f"/transactions/{row.id}/category", json={"category_id": None}, headers=AUTH
    )

    assert (response.json()["category_id"], response.json()["categorized_by"]) == (None, None)


async def test_a_split_transaction_cannot_be_categorized_as_a_whole(
    client: AsyncClient, session: AsyncSession
) -> None:
    row = await make_transaction(session, amount_cents=-1_000)
    await make_split(session, row, amount_cents=-400)
    await make_split(session, row, amount_cents=-600)
    category = await make_category(session)

    response = await client.patch(
        f"/transactions/{row.id}/category", json={"category_id": category.id}, headers=AUTH
    )

    assert response.status_code == 409


@pytest.mark.parametrize("missing", ["transaction", "category"])
async def test_categorizing_something_unknown_is_404(
    client: AsyncClient, session: AsyncSession, missing: str
) -> None:
    row = await make_transaction(session)
    category = await make_category(session, kind=CategoryKind.EXPENSE)
    transaction_id = 999_999 if missing == "transaction" else row.id
    category_id = 999_999 if missing == "category" else category.id

    response = await client.patch(
        f"/transactions/{transaction_id}/category",
        json={"category_id": category_id},
        headers=AUTH,
    )

    assert response.status_code == 404


async def test_categorizing_requires_auth(client: AsyncClient) -> None:
    response = await client.patch("/transactions/1/category", json={"category_id": None})

    assert response.status_code == 401


async def test_a_manual_transaction_created_with_a_category_is_manual(
    client: AsyncClient, session: AsyncSession
) -> None:
    row = await make_transaction(session)
    category = await make_category(session)

    created = await client.post(
        "/transactions",
        json={
            "account_id": row.account_id,
            "booked_on": "2026-02-01",
            "amount_cents": -500,
            "description": "Market",
            "category_id": category.id,
        },
        headers=AUTH,
    )

    assert created.json()["categorized_by"] == "manual"
