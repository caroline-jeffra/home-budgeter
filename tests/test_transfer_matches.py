"""Tests for the transfer match endpoints and the schema under them."""

from datetime import datetime
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import (
    Account,
    CategorizedBy,
    CategoryKind,
    Transaction,
    TransactionSplit,
    TransferMatchRow,
)
from app.rules import apply_rules
from tests.error_helpers import error_of
from tests.factories import (
    make_account,
    make_category,
    make_rule,
    make_split,
    make_transaction,
    make_transfer_match,
)

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def _pair(
    session: AsyncSession, sent: int = -50_000, received: int = 50_000, **kwargs: Any
) -> tuple[Transaction, Transaction]:
    """An outflow and an inflow in two different accounts."""
    out_account = await make_account(session)
    in_account = await make_account(session)
    source = await make_transaction(session, out_account, amount_cents=sent, **kwargs)
    destination = await make_transaction(session, in_account, amount_cents=received)
    return source, destination


async def _match(
    client: AsyncClient, source: Transaction, destination: Transaction, gap: int | None = None
) -> Response:
    body: dict[str, Any] = {"source_id": source.id, "destination_id": destination.id}
    if gap is not None:
        body["gap_category_id"] = gap
    return await client.post("/transfer-matches", json=body, headers=AUTH)


async def _splits(session: AsyncSession, row: Transaction) -> list[tuple[int | None, int]]:
    rows = await session.scalars(
        select(TransactionSplit)
        .where(TransactionSplit.transaction_id == row.id)
        .order_by(TransactionSplit.id)
        .execution_options(populate_existing=True)
    )
    return [(s.category_id, s.amount_cents) for s in rows.all()]


async def test_an_exact_match_is_201_with_a_location_and_no_gap(
    client: AsyncClient, root_client: AsyncClient, session: AsyncSession
) -> None:
    source, destination = await _pair(session)

    response = await _match(client, source, destination)

    assert response.status_code == 201
    body = response.json()
    assert response.headers["Location"] == f"/v1/transfer-matches/{body['id']}"
    followed = await root_client.get(response.headers["Location"], headers=AUTH)
    assert (followed.status_code, followed.json()) == (200, body)
    assert body == {
        "id": body["id"],
        "source_id": source.id,
        "destination_id": destination.id,
        "source_amount_cents": -50_000,
        "destination_amount_cents": 50_000,
        "gap_split_id": None,
        "gap_cents": 0,
        "gap_category_id": None,
    }
    assert await _splits(session, source) == [(None, -50_000)]
    assert await _splits(session, destination) == [(None, 50_000)]


async def test_a_lossy_match_writes_the_gap_split_on_the_larger_row(
    client: AsyncClient, session: AsyncSession
) -> None:
    fees = await make_category(session, name="Fees")
    source, destination = await _pair(session, -50_000, 49_850)

    response = await _match(client, source, destination, fees.id)

    assert response.status_code == 201
    body = response.json()
    assert body["gap_cents"] == -150
    assert body["gap_category_id"] == fees.id
    assert await _splits(session, source) == [(None, -49_850), (fees.id, -150)]
    assert await _splits(session, destination) == [(None, 49_850)]
    gap = await session.get(TransactionSplit, body["gap_split_id"])
    assert gap is not None and gap.transaction_id == source.id
    await session.refresh(source)
    assert source.category_id is None


async def test_a_gain_gap_lands_on_the_destination(
    client: AsyncClient, session: AsyncSession
) -> None:
    interest = await make_category(session, name="Interest", kind=CategoryKind.INCOME)
    source, destination = await _pair(session, -49_850, 50_000)

    response = await _match(client, source, destination, interest.id)

    assert response.status_code == 201
    assert response.json()["gap_cents"] == 150
    assert await _splits(session, destination) == [(None, 49_850), (interest.id, 150)]
    assert await _splits(session, source) == [(None, -49_850)]


async def test_unmatch_restores_both_rows_as_they_were(
    client: AsyncClient, session: AsyncSession
) -> None:
    fees = await make_category(session, name="Fees")
    groceries = await make_category(session, name="Groceries")
    # The larger row was categorized by a rule: it must stay open to the rules afterwards.
    source, destination = await _pair(
        session,
        -50_000,
        49_850,
        category_id=groceries.id,
        categorized_by=CategorizedBy.RULE,
    )
    match = (await _match(client, source, destination, fees.id)).json()
    await session.refresh(source)
    assert (source.category_id, source.categorized_by) == (None, CategorizedBy.RULE)

    response = await client.delete(f"/transfer-matches/{match['id']}", headers=AUTH)

    assert response.status_code == 204
    await session.refresh(source)
    await session.refresh(destination)
    restored = (source.category_id, source.categorized_by)
    assert restored == (groceries.id, CategorizedBy.RULE)
    assert (destination.category_id, destination.categorized_by) == (None, None)
    assert await _splits(session, source) == [(groceries.id, -50_000)]
    assert await _splits(session, destination) == [(None, 49_850)]
    memberships = await session.scalars(select(TransferMatchRow))
    assert memberships.all() == []
    assert (
        await client.delete(f"/transfer-matches/{match['id']}", headers=AUTH)
    ).status_code == 404


async def test_the_same_transaction_on_both_sides_is_422(
    client: AsyncClient, session: AsyncSession
) -> None:
    source, _ = await _pair(session)

    response = await _match(client, source, source)

    assert response.status_code == 422


async def test_an_unknown_row_is_404_before_anything_else(
    client: AsyncClient, session: AsyncSession
) -> None:
    source, _ = await _pair(session)

    response = await client.post(
        "/transfer-matches",
        json={"source_id": source.id, "destination_id": 999_999, "gap_category_id": 999_998},
        headers=AUTH,
    )

    assert response.status_code == 404
    assert "999999" in error_of(response).message


async def test_rows_in_one_account_are_422(client: AsyncClient, session: AsyncSession) -> None:
    account = await make_account(session)
    source = await make_transaction(session, account, amount_cents=-100)
    destination = await make_transaction(session, account, amount_cents=100)

    response = await _match(client, source, destination)

    assert response.status_code == 422
    assert "account" in error_of(response).message


@pytest.mark.parametrize(("sent", "received"), [(100, 100), (-100, -100), (0, 100), (-100, 0)])
async def test_wrong_signs_are_422(
    client: AsyncClient, session: AsyncSession, sent: int, received: int
) -> None:
    source, destination = await _pair(session, sent, received)

    response = await _match(client, source, destination)

    assert response.status_code == 422


async def test_a_row_already_matched_is_409_and_a_repeat_too(
    client: AsyncClient, session: AsyncSession
) -> None:
    source, destination = await _pair(session)
    assert (await _match(client, source, destination)).status_code == 201
    other_account = await make_account(session)
    other = await make_transaction(session, other_account, amount_cents=50_000)

    repeat = await _match(client, source, destination)
    shares_source = await _match(client, source, other)

    assert (repeat.status_code, shares_source.status_code) == (409, 409)
    assert str(source.id) in error_of(shares_source).message


async def test_a_split_row_is_409(client: AsyncClient, session: AsyncSession) -> None:
    food = await make_category(session)
    source, destination = await _pair(session)
    await make_split(session, source, amount_cents=-20_000, category_id=food.id)
    await make_split(session, source, amount_cents=-30_000)

    response = await _match(client, source, destination)

    assert response.status_code == 409
    assert str(source.id) in error_of(response).message


async def test_the_gap_category_checks_run_in_order(
    client: AsyncClient, session: AsyncSession
) -> None:
    retired = await make_category(session, archived_at=datetime(2026, 5, 1))
    transfer = await make_category(session, kind=CategoryKind.TRANSFER)
    equal_source, equal_destination = await _pair(session)
    lossy_source, lossy_destination = await _pair(session, -1_000, 990)

    needless = await _match(client, equal_source, equal_destination, transfer.id)
    missing = await _match(client, lossy_source, lossy_destination)
    unknown = await _match(client, lossy_source, lossy_destination, 999_999)
    deactivated = await _match(client, lossy_source, lossy_destination, retired.id)
    of_transfer_kind = await _match(client, lossy_source, lossy_destination, transfer.id)

    assert [r.status_code for r in (needless, missing, unknown, deactivated, of_transfer_kind)] == [
        422,
        422,
        404,
        409,
        422,
    ]
    assert "10 cents" in error_of(missing).message
    assert await _splits(session, lossy_source) == [(None, -1_000)]


async def test_a_matched_row_is_checked_before_its_gap_category(
    client: AsyncClient, session: AsyncSession
) -> None:
    source, destination = await _pair(session)
    await _match(client, source, destination)

    response = await _match(client, source, destination, 999_999)

    assert response.status_code == 409


async def test_a_row_cannot_be_in_two_matches_in_the_database(session: AsyncSession) -> None:
    source, destination = await _pair(session)
    await make_transfer_match(session, source, destination)
    other_account = await make_account(session)
    other = await make_transaction(session, other_account, amount_cents=50_000)

    with pytest.raises(IntegrityError, match="pk_transfer_match_rows"):
        await make_transfer_match(session, source, other)


async def test_a_row_cannot_be_matched_with_itself_in_the_database(
    session: AsyncSession,
) -> None:
    row = await make_transaction(session)

    with pytest.raises(IntegrityError, match="distinct_rows"):
        await make_transfer_match(session, row, row)


async def test_list_filters_by_transaction_and_account(
    client: AsyncClient, session: AsyncSession
) -> None:
    first_source, first_destination = await _pair(session)
    second_source, second_destination = await _pair(session)
    first = (await _match(client, first_source, first_destination)).json()
    second = (await _match(client, second_source, second_destination)).json()

    everything = await client.get("/transfer-matches", headers=AUTH)
    by_row = await client.get(
        f"/transfer-matches?transaction_id={second_destination.id}", headers=AUTH
    )
    account = await session.get(Account, first_source.account_id)
    assert account is not None
    by_account = await client.get(f"/transfer-matches?account_id={account.id}", headers=AUTH)
    limited = await client.get("/transfer-matches?limit=1", headers=AUTH)

    assert [m["id"] for m in everything.json()["items"]] == [first["id"], second["id"]]
    assert [m["id"] for m in by_row.json()["items"]] == [second["id"]]
    assert [m["id"] for m in by_account.json()["items"]] == [first["id"]]
    assert [m["id"] for m in limited.json()["items"]] == [first["id"]]


async def test_the_endpoints_require_auth(client: AsyncClient) -> None:
    assert (await client.post("/transfer-matches", json={})).status_code == 401
    assert (await client.get("/transfer-matches")).status_code == 401
    assert (await client.delete("/transfer-matches/1")).status_code == 401


async def test_categorizing_a_matched_row_is_409_and_changes_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    source, destination = await _pair(session)
    await make_transfer_match(session, source, destination)
    groceries = await make_category(session)

    response = await client.patch(
        f"/transactions/{source.id}/category",
        json={"category_id": groceries.id, "learn": False},
        headers=AUTH,
    )

    assert response.status_code == 409
    assert "transfer match" in error_of(response).message
    await session.refresh(source)
    assert (source.category_id, source.categorized_by) == (None, None)


async def test_bulk_categorizing_a_matched_row_is_409_naming_it(
    client: AsyncClient, session: AsyncSession
) -> None:
    source, destination = await _pair(session)
    await make_transfer_match(session, source, destination)
    plain = await make_transaction(session)
    groceries = await make_category(session)

    response = await client.post(
        "/transactions/categorize",
        json={"transaction_ids": [plain.id, destination.id], "category_id": groceries.id},
        headers=AUTH,
    )

    assert response.status_code == 409
    detail = error_of(response).message
    assert str(destination.id) in detail
    assert str(plain.id) not in detail


async def test_the_rule_run_leaves_a_matched_row_alone(session: AsyncSession) -> None:
    rule = await make_rule(session)
    source, destination = await _pair(session, description=rule.match_token)
    await make_transfer_match(session, source, destination)
    loose = await make_transaction(session, description=rule.match_token)

    assert await apply_rules(session) == 1

    await session.refresh(source)
    await session.refresh(loose)
    assert source.category_id is None
    assert loose.category_id == rule.category_id
