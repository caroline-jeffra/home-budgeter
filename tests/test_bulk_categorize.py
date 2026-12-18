"""Tests for categorizing many transactions in one request."""

from datetime import datetime
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import CategorizedBy, CategoryRule, MatchType, Transaction, TransactionSplit
from tests.error_helpers import error_of
from tests.factories import make_category, make_rule, make_split, make_transaction

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def _bulk(client: AsyncClient, body: dict[str, Any]) -> Response:
    return await client.post("/transactions/categorize", json=body, headers=AUTH)


async def test_it_sets_the_category_by_hand_and_moves_each_split(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    rows = [await make_transaction(session) for _ in range(2)]
    splits = [await make_split(session, row) for row in rows]

    response = await _bulk(
        client, {"transaction_ids": [row.id for row in rows], "category_id": category.id}
    )

    assert response.status_code == 200
    assert response.json()["categorized"] == 2
    for row, split in zip(rows, splits, strict=True):
        await session.refresh(row)
        await session.refresh(split)
        assert (row.category_id, row.categorized_by) == (category.id, CategorizedBy.MANUAL)
        assert split.category_id == category.id


async def test_it_overwrites_a_category_a_row_already_has(
    client: AsyncClient, session: AsyncSession
) -> None:
    old, new = await make_category(session), await make_category(session)
    row = await make_transaction(session, category_id=old.id, categorized_by=CategorizedBy.RULE)

    await _bulk(client, {"transaction_ids": [row.id], "category_id": new.id})

    await session.refresh(row)
    assert (row.category_id, row.categorized_by) == (new.id, CategorizedBy.MANUAL)


async def test_it_learns_one_exact_rule_per_distinct_description(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    first = await make_transaction(session, description="albert heijn")
    again = await make_transaction(session, description="albert heijn")
    other = await make_transaction(session, description="jumbo")

    response = await _bulk(
        client,
        {"transaction_ids": [first.id, again.id, other.id], "category_id": category.id},
    )

    rules = (await session.scalars(select(CategoryRule).order_by(CategoryRule.match_token))).all()
    assert [(rule.match_token, rule.category_id) for rule in rules] == [
        ("albert heijn", category.id),
        ("jumbo", category.id),
    ]
    assert sorted(response.json()["rule_ids"]) == sorted(rule.id for rule in rules)


async def test_also_categorized_counts_only_rows_outside_the_request(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    inside = await make_transaction(session, description="albert heijn")
    twin = await make_transaction(session, description="albert heijn")
    cleared = await make_transaction(
        session, description="albert heijn", categorized_by=CategorizedBy.MANUAL
    )

    response = await _bulk(client, {"transaction_ids": [inside.id], "category_id": category.id})

    assert response.json()["also_categorized"] == 1
    await session.refresh(twin)
    await session.refresh(cleared)
    assert twin.category_id == category.id
    assert cleared.category_id is None


async def test_a_learned_rule_takes_the_lowest_id_row_as_its_source(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    first = await make_transaction(session, description="albert heijn")
    again = await make_transaction(session, description="albert heijn")

    await _bulk(client, {"transaction_ids": [again.id, first.id], "category_id": category.id})

    rule = (await session.scalars(select(CategoryRule))).one()
    assert rule.source_transaction_id == first.id


async def test_also_categorized_leaves_out_rows_an_older_rule_took_in_the_same_run(
    client: AsyncClient, session: AsyncSession
) -> None:
    category, other = await make_category(session), await make_category(session)
    await make_rule(session, other, match_token="jumbo", match_type=MatchType.EXACT)
    inside = await make_transaction(session, description="albert heijn")
    await make_transaction(session, description="albert heijn")
    older_rules = await make_transaction(session, description="jumbo")

    response = await _bulk(client, {"transaction_ids": [inside.id], "category_id": category.id})

    await session.refresh(older_rules)
    assert older_rules.category_id == other.id
    assert response.json()["also_categorized"] == 1


async def test_an_unknown_field_is_422(client: AsyncClient, session: AsyncSession) -> None:
    category = await make_category(session)
    row = await make_transaction(session)

    response = await _bulk(
        client, {"transaction_ids": [row.id], "category_id": category.id, "lern": False}
    )

    assert response.status_code == 422


async def test_errors_come_in_the_documented_order(
    client: AsyncClient, session: AsyncSession
) -> None:
    retired = await make_category(session, name="Retired", archived_at=datetime(2026, 5, 1))
    split_row = await make_transaction(session)
    await make_split(
        session, split_row, amount_cents=-500, category_id=(await make_category(session)).id
    )
    await make_split(session, split_row, amount_cents=-750)

    no_category = await _bulk(client, {"transaction_ids": [999_999], "category_id": 999_998})
    no_row = await _bulk(client, {"transaction_ids": [999_999], "category_id": retired.id})
    deactivated = await _bulk(
        client, {"transaction_ids": [split_row.id], "category_id": retired.id}
    )

    assert (no_category.status_code, "category" in error_of(no_category).message) == (404, True)
    assert (no_row.status_code, "999999" in error_of(no_row).message) == (404, True)
    assert (deactivated.status_code, "Retired" in error_of(deactivated).message) == (409, True)


async def test_learn_false_teaches_nothing(client: AsyncClient, session: AsyncSession) -> None:
    category = await make_category(session)
    row = await make_transaction(session, description="albert heijn")

    response = await _bulk(
        client, {"transaction_ids": [row.id], "category_id": category.id, "learn": False}
    )

    assert (response.json()["rule_ids"], response.json()["also_categorized"]) == ([], 0)
    assert (await session.scalars(select(CategoryRule))).all() == []


async def test_clearing_teaches_nothing_and_marks_rows_as_decided_by_hand(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(session, category_id=category.id, description="albert heijn")

    response = await _bulk(client, {"transaction_ids": [row.id], "category_id": None})

    assert response.json() == {"categorized": 1, "rule_ids": [], "also_categorized": 0}
    await session.refresh(row)
    assert (row.category_id, row.categorized_by) == (None, CategorizedBy.MANUAL)
    assert (await session.scalars(select(CategoryRule))).all() == []


async def _snapshot(session: AsyncSession) -> list[tuple[Any, ...]]:
    """Every transaction, split and rule, so a failed request can be shown to change none."""
    rows = (
        await session.execute(
            select(Transaction.id, Transaction.category_id, Transaction.categorized_by).order_by(
                Transaction.id
            )
        )
    ).all()
    splits = (
        await session.execute(
            select(TransactionSplit.id, TransactionSplit.category_id).order_by(TransactionSplit.id)
        )
    ).all()
    rules = (
        await session.execute(
            select(CategoryRule.id, CategoryRule.category_id, CategoryRule.times_applied).order_by(
                CategoryRule.id
            )
        )
    ).all()
    return [tuple(row) for found in (rows, splits, rules) for row in found]


async def test_an_unknown_id_is_404_naming_it_and_changes_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(session)
    before = await _snapshot(session)

    response = await _bulk(
        client, {"transaction_ids": [row.id, 999_998, 999_999], "category_id": category.id}
    )

    assert response.status_code == 404
    assert "999998" in error_of(response).message and "999999" in error_of(response).message
    assert await _snapshot(session) == before


async def test_a_split_row_is_409_naming_it_and_changes_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    plain = await make_transaction(session)
    split_row = await make_transaction(session)
    await make_split(
        session, split_row, amount_cents=-500, category_id=(await make_category(session)).id
    )
    await make_split(session, split_row, amount_cents=-750)
    before = await _snapshot(session)

    response = await _bulk(
        client, {"transaction_ids": [plain.id, split_row.id], "category_id": category.id}
    )

    assert response.status_code == 409
    assert str(split_row.id) in error_of(response).message
    assert await _snapshot(session) == before


async def test_unknown_and_split_together_answer_404_with_the_unknown_ids_only(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    split_row = await make_transaction(session)
    await make_split(
        session, split_row, amount_cents=-500, category_id=(await make_category(session)).id
    )
    await make_split(session, split_row, amount_cents=-750)

    response = await _bulk(
        client, {"transaction_ids": [split_row.id, 999_999], "category_id": category.id}
    )

    assert response.status_code == 404
    assert "999999" in error_of(response).message
    assert str(split_row.id) not in error_of(response).message


async def test_an_unknown_category_is_404(client: AsyncClient, session: AsyncSession) -> None:
    row = await make_transaction(session)

    response = await _bulk(client, {"transaction_ids": [row.id], "category_id": 999_999})

    assert response.status_code == 404


async def test_a_deactivated_category_is_409(client: AsyncClient, session: AsyncSession) -> None:
    category = await make_category(session, name="Retired", archived_at=datetime(2026, 5, 1))
    row = await make_transaction(session)

    response = await _bulk(client, {"transaction_ids": [row.id], "category_id": category.id})

    assert response.status_code == 409
    assert "Retired" in error_of(response).message


async def test_an_empty_list_repeated_ids_and_too_many_ids_are_422(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(session)

    empty = await _bulk(client, {"transaction_ids": [], "category_id": category.id})
    repeated = await _bulk(
        client, {"transaction_ids": [row.id, row.id], "category_id": category.id}
    )
    too_many = await _bulk(
        client, {"transaction_ids": list(range(1, 502)), "category_id": category.id}
    )

    assert (empty.status_code, repeated.status_code, too_many.status_code) == (422, 422, 422)


async def test_it_requires_auth(client: AsyncClient) -> None:
    response = await client.post(
        "/transactions/categorize", json={"transaction_ids": [1], "category_id": None}
    )

    assert response.status_code == 401
