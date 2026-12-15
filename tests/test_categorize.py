"""Tests for category kinds and categorizing a transaction by hand."""

from datetime import datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.ingest import NORMALIZER_VERSION
from app.models import CategorizedBy, CategoryKind, CategoryRule, MatchType, Transaction
from tests.error_helpers import error_of
from tests.factories import make_category, make_rule, make_split, make_transaction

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


async def test_clearing_a_category_marks_the_row_as_decided_by_hand(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(
        session, category_id=category.id, categorized_by=CategorizedBy.RULE
    )

    response = await client.patch(
        f"/transactions/{row.id}/category", json={"category_id": None}, headers=AUTH
    )

    assert (response.json()["category_id"], response.json()["categorized_by"]) == (None, "manual")


async def test_a_split_transaction_cannot_be_categorized_as_a_whole(
    client: AsyncClient, session: AsyncSession
) -> None:
    row = await make_transaction(session, amount_cents=-1_000)
    await make_split(session, row, amount_cents=-400, category_id=(await make_category(session)).id)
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


async def _rules(session: AsyncSession) -> list[CategoryRule]:
    """Every rule, read back through a fresh query."""
    query = select(CategoryRule).order_by(CategoryRule.id).execution_options(populate_existing=True)
    return list((await session.scalars(query)).all())


async def _fresh(session: AsyncSession, row: Transaction) -> Transaction:
    """The row as the database has it now."""
    await session.refresh(row)
    return row


async def _categorize(
    client: AsyncClient, row: Transaction, category_id: int | None, **extra: bool
) -> dict[str, object]:
    """PATCHes a category onto a row, asserts a 200 and returns the body."""
    response = await client.patch(
        f"/transactions/{row.id}/category",
        json={"category_id": category_id, **extra},
        headers=AUTH,
    )
    assert response.status_code == 200
    body: dict[str, object] = response.json()
    return body


async def test_categorizing_learns_an_exact_rule_and_categorizes_the_matching_rows(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(session, description="albert heijn")
    twin = await make_transaction(session, description="albert heijn")
    other = await make_transaction(session, description="albert heijn amsterdam")

    body = await _categorize(client, row, category.id)

    [rule] = await _rules(session)
    assert (rule.match_token, rule.match_type, rule.category_id) == (
        "albert heijn",
        MatchType.EXACT,
        category.id,
    )
    assert (rule.source_transaction_id, rule.normalizer_version) == (row.id, NORMALIZER_VERSION)
    assert (body["rule_id"], body["also_categorized"]) == (rule.id, 1)
    assert rule.times_applied == 1
    twin = await _fresh(session, twin)
    assert (twin.category_id, twin.categorized_by) == (category.id, CategorizedBy.RULE)
    assert (await _fresh(session, other)).category_id is None
    row = await _fresh(session, row)
    assert (row.category_id, row.categorized_by) == (category.id, CategorizedBy.MANUAL)


async def test_learn_false_changes_only_that_row(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(session, description="albert heijn")
    twin = await make_transaction(session, description="albert heijn")
    await make_rule(session, match_token="heijn")

    body = await _categorize(client, row, category.id, learn=False)

    assert (body["rule_id"], body["also_categorized"]) == (None, 0)
    assert [r.match_token for r in await _rules(session)] == ["heijn"]
    assert (await _fresh(session, twin)).category_id is None
    assert (await _fresh(session, row)).category_id == category.id


async def test_learning_repoints_an_exact_rule_already_loaded_in_the_session(
    client: AsyncClient, session: AsyncSession
) -> None:
    old = await make_category(session)
    new = await make_category(session)
    stale_source = await make_transaction(session, description="albert heijn")
    rule = await make_rule(
        session,
        old,
        match_token="albert heijn",
        match_type=MatchType.EXACT,
        source_transaction_id=stale_source.id,
        normalizer_version=NORMALIZER_VERSION + 1,
    )
    row = await make_transaction(
        session, description="albert heijn", normalizer_version=NORMALIZER_VERSION - 1
    )
    twin = await make_transaction(session, description="albert heijn")

    body = await _categorize(client, row, new.id)

    [stored] = await _rules(session)
    assert stored.id == rule.id == body["rule_id"]
    assert (stored.category_id, stored.source_transaction_id, stored.normalizer_version) == (
        new.id,
        row.id,
        NORMALIZER_VERSION - 1,
    )
    assert body["also_categorized"] == 2
    assert (await _fresh(session, twin)).category_id == new.id
    assert (await _fresh(session, stale_source)).category_id == new.id


async def test_also_categorized_counts_only_the_learned_rules_rows(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    unrelated = await make_rule(session, match_token="jumbo")
    row = await make_transaction(session, description="albert heijn")
    await make_transaction(session, description="albert heijn")
    jumbo = await make_transaction(session, description="jumbo utrecht")

    body = await _categorize(client, row, category.id)

    assert body["also_categorized"] == 1
    assert (await _fresh(session, jumbo)).category_id == unrelated.category_id


async def test_a_stronger_contains_rule_does_not_claim_the_row_being_categorized(
    client: AsyncClient, session: AsyncSession
) -> None:
    mine = await make_category(session)
    stronger = await make_rule(session, match_token="albert heijn", times_applied=50)
    row = await make_transaction(session, description="albert heijn")
    twin = await make_transaction(session, description="albert heijn")

    body = await _categorize(client, row, mine.id)

    row = await _fresh(session, row)
    assert (row.category_id, row.categorized_by) == (mine.id, CategorizedBy.MANUAL)
    assert body["also_categorized"] == 1
    assert (await _fresh(session, twin)).category_id == mine.id
    assert stronger.category_id != mine.id


async def test_an_empty_description_is_categorized_but_teaches_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    await make_rule(session, match_token="jumbo")
    row = await make_transaction(session, description="")
    waiting = await make_transaction(session, description="jumbo utrecht")

    body = await _categorize(client, row, category.id)

    assert (body["category_id"], body["rule_id"], body["also_categorized"]) == (
        category.id,
        None,
        0,
    )
    assert [r.match_token for r in await _rules(session)] == ["jumbo"]
    assert (await _fresh(session, waiting)).category_id is None


async def test_clearing_a_category_ignores_learn_and_keeps_rules(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    await make_rule(session, category, match_token="albert heijn", match_type=MatchType.EXACT)
    await make_rule(session, match_token="jumbo")
    row = await make_transaction(
        session,
        description="albert heijn",
        category_id=category.id,
        categorized_by=CategorizedBy.MANUAL,
    )
    waiting = await make_transaction(session, description="jumbo utrecht")

    body = await _categorize(client, row, None, learn=True)

    assert (body["category_id"], body["rule_id"], body["also_categorized"]) == (None, None, 0)
    assert len(await _rules(session)) == 2
    assert (await _fresh(session, waiting)).category_id is None


async def test_categorize_errors_come_in_the_documented_order(
    client: AsyncClient, session: AsyncSession
) -> None:
    retired = await make_category(session, name="Retired", archived_at=datetime(2026, 5, 1))
    split_row = await make_transaction(session)
    await make_split(
        session, split_row, amount_cents=-500, category_id=(await make_category(session)).id
    )
    await make_split(session, split_row, amount_cents=-750)

    async def categorize(transaction_id: int, category_id: int) -> tuple[int, str]:
        response = await client.patch(
            f"/transactions/{transaction_id}/category",
            json={"category_id": category_id},
            headers=AUTH,
        )
        return response.status_code, error_of(response).message

    assert await categorize(999_999, 999_998) == (404, "No transaction with id 999999")
    assert await categorize(split_row.id, 999_998) == (404, "No category with id 999998")
    assert await categorize(split_row.id, retired.id) == (409, "Category Retired is deactivated")
