"""Tests relating to Transactions endpoints."""

from datetime import date

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import CategorizedBy, TransactionSplit
from tests.error_helpers import details_of, error_of
from tests.factories import (
    make_account,
    make_budget_period,
    make_category,
    make_split,
    make_transaction,
    make_transfer_match,
)

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def test_create_makes_a_transaction_and_one_full_amount_split(
    client: AsyncClient, session: AsyncSession
) -> None:
    """The invariant: exactly one split, equal to the transaction's amount."""
    account = await make_account(session)
    created = await client.post(
        "/transactions",
        json={
            "account_id": account.id,
            "booked_on": "2026-03-10",
            "amount_cents": -1005,
            "description": "Groceries",
        },
        headers=AUTH,
    )
    assert created.status_code == 201

    splits = (await session.scalars(select(TransactionSplit))).all()
    assert len(splits) == 1
    assert splits[0].amount_cents == -1005
    assert splits[0].transaction_id == created.json()["id"]


async def test_amount_survives_as_an_exact_integer(
    client: AsyncClient, session: AsyncSession
) -> None:
    """1005 must not have become 1004.99999 anywhere in the round trip."""
    account = await make_account(session)
    created = await client.post(
        "/transactions",
        json={
            "account_id": account.id,
            "booked_on": "2026-03-10",
            "amount_cents": 1005,
            "description": "Refund",
        },
        headers=AUTH,
    )
    body = created.json()
    assert body["amount_cents"] == 1005
    assert isinstance(body["amount_cents"], int)


async def test_date_filter_bounds_are_inclusive(client: AsyncClient, session: AsyncSession) -> None:
    """A transaction booked exactly on either bound is returned."""
    account = await make_account(session)
    for day in (1, 15, 31):
        await make_transaction(session, account, booked_on=date(2026, 3, day))
    await session.commit()

    listed = await client.get(
        "/transactions",
        params={"date_from": "2026-03-01", "date_to": "2026-03-31"},
        headers=AUTH,
    )
    assert len(listed.json()["items"]) == 3


async def test_date_filter_excludes_outside_the_range(
    client: AsyncClient, session: AsyncSession
) -> None:
    """One day either side of the bounds is excluded."""
    account = await make_account(session)
    for day in (1, 15, 31):
        await make_transaction(session, account, booked_on=date(2026, 3, day))
    await session.commit()

    listed = await client.get(
        "/transactions",
        params={"date_from": "2026-03-02", "date_to": "2026-03-30"},
        headers=AUTH,
    )
    assert [t["booked_on"] for t in listed.json()["items"]] == ["2026-03-15"]


async def test_account_filter_isolates(client: AsyncClient, session: AsyncSession) -> None:
    """Only the requested account's transactions come back."""
    wanted = await make_account(session)
    other = await make_account(session)
    await make_transaction(session, wanted, description="Mine")
    await make_transaction(session, other, description="Theirs")
    await session.commit()

    listed = await client.get("/transactions", params={"account_id": wanted.id}, headers=AUTH)
    assert [t["description"] for t in listed.json()["items"]] == ["Mine"]


async def test_combined_filters_intersect(client: AsyncClient, session: AsyncSession) -> None:
    """Account and date range, not account or date range."""
    wanted = await make_account(session)
    other = await make_account(session)
    await make_transaction(session, wanted, booked_on=date(2026, 3, 15), description="Hit")
    await make_transaction(session, wanted, booked_on=date(2026, 6, 15), description="Wrong date")
    await make_transaction(session, other, booked_on=date(2026, 3, 15), description="Wrong account")
    await session.commit()

    listed = await client.get(
        "/transactions",
        params={"account_id": wanted.id, "date_from": "2026-03-01", "date_to": "2026-03-31"},
        headers=AUTH,
    )
    assert [t["description"] for t in listed.json()["items"]] == ["Hit"]


async def test_transactions_require_auth(client: AsyncClient) -> None:
    """Both transaction endpoints sit on the authenticated router."""
    assert (await client.get("/transactions")).status_code == 401
    assert (await client.post("/transactions")).status_code == 401


async def test_unknown_account_id_is_an_unknown_reference(client: AsyncClient) -> None:
    """A foreign key violation is a malformed request, not a 500."""
    response = await client.post(
        "/transactions",
        json={
            "account_id": 999_999,
            "booked_on": "2026-03-10",
            "amount_cents": -100,
            "description": "Nowhere",
        },
        headers=AUTH,
    )
    assert (response.status_code, error_of(response).code) == (422, "unknown_reference")
    assert details_of(response)[0]["loc"] == ["body", "account_id"]


async def _listed(client: AsyncClient, query: str) -> list[int]:
    """GETs /transactions with a query string, asserts a 200 and returns the ids in order."""
    response = await client.get(f"/transactions?{query}", headers=AUTH)
    assert response.status_code == 200
    return [row["id"] for row in response.json()["items"]]


async def test_category_filter_keeps_only_that_category(
    client: AsyncClient, session: AsyncSession
) -> None:
    groceries = await make_category(session)
    other = await make_category(session)
    inside = await make_transaction(session, category_id=groceries.id)
    await make_transaction(session, category_id=other.id)
    await make_transaction(session)

    assert await _listed(client, f"category_id={groceries.id}") == [inside.id]


async def test_category_filter_keeps_a_row_with_any_split_in_the_category(
    client: AsyncClient, session: AsyncSession
) -> None:
    food = await make_category(session)
    fun = await make_category(session)
    divided = await make_transaction(session, amount_cents=-1_000)
    await make_split(session, divided, amount_cents=-400, category_id=food.id)
    await make_split(session, divided, amount_cents=-600, category_id=fun.id)

    assert await _listed(client, f"category_id={food.id}") == [divided.id]
    assert await _listed(client, f"category_id={fun.id}") == [divided.id]


async def test_uncategorized_filter_keeps_a_row_with_a_remainder_split(
    client: AsyncClient, session: AsyncSession
) -> None:
    food = await make_category(session)
    partly = await make_transaction(session, amount_cents=-1_000)
    await make_split(session, partly, amount_cents=-400, category_id=food.id)
    await make_split(session, partly, amount_cents=-600)

    assert await _listed(client, "uncategorized=true") == [partly.id]


async def test_an_unknown_category_filter_lists_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_transaction(session)

    assert await _listed(client, "category_id=999999") == []


async def test_uncategorized_filter_keeps_rows_with_no_category_outside_transfers(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    loose = await make_transaction(session)
    cleared = await make_transaction(session, categorized_by=CategorizedBy.MANUAL)
    await make_transaction(session, category_id=category.id)
    source = await make_transaction(session)
    destination = await make_transaction(session)
    await make_transfer_match(session, source, destination)

    assert sorted(await _listed(client, "uncategorized=true")) == [loose.id, cleared.id]


async def test_uncategorized_false_is_the_same_as_leaving_it_out(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    await make_transaction(session)
    await make_transaction(session, category_id=category.id)

    assert await _listed(client, "uncategorized=false") == await _listed(client, "")


async def test_category_and_uncategorized_together_are_422(client: AsyncClient) -> None:
    response = await client.get("/transactions?category_id=1&uncategorized=true", headers=AUTH)

    assert response.status_code == 422


async def test_period_filter_uses_the_transacted_date(
    client: AsyncClient, session: AsyncSession
) -> None:
    """No budget period exists for the month; the filter still works."""
    inside = await make_transaction(session, booked_on=date(2026, 4, 30))
    await make_transaction(session, booked_on=date(2026, 5, 1))
    on_card = await make_transaction(
        session, booked_on=date(2026, 5, 3), transacted_on=date(2026, 4, 28)
    )

    assert sorted(await _listed(client, "period=2026-04")) == [inside.id, on_card.id]


async def test_a_malformed_period_is_422(client: AsyncClient) -> None:
    response = await client.get("/transactions?period=2026-13", headers=AUTH)

    assert response.status_code == 422


async def test_filters_combine_with_account_and_dates(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    hit = await make_transaction(session, account, booked_on=date(2026, 4, 10))
    await make_transaction(session, booked_on=date(2026, 4, 10))
    await make_transaction(session, account, booked_on=date(2026, 4, 2))
    await make_transaction(session, account, booked_on=date(2026, 3, 10))

    query = f"account_id={account.id}&period=2026-04&uncategorized=true&date_from=2026-04-05"
    assert await _listed(client, query) == [hit.id]


async def test_the_uncategorized_list_matches_the_status_count(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    category = await make_category(session)
    expected = [
        (await make_transaction(session, booked_on=date(2026, 5, 4))).id,
        # Booked in the next month, transacted in May: counts.
        (
            await make_transaction(
                session, booked_on=date(2026, 6, 2), transacted_on=date(2026, 5, 30)
            )
        ).id,
        (
            await make_transaction(
                session, booked_on=date(2026, 5, 9), categorized_by=CategorizedBy.MANUAL
            )
        ).id,
    ]
    # Booked in May, transacted in April: does not count.
    await make_transaction(session, booked_on=date(2026, 5, 2), transacted_on=date(2026, 4, 29))
    await make_transaction(session, booked_on=date(2026, 5, 5), category_id=category.id)
    await make_transfer_match(
        session,
        await make_transaction(session, booked_on=date(2026, 5, 6)),
        await make_transaction(session, booked_on=date(2026, 5, 7)),
    )

    listed = await _listed(client, "period=2026-05&uncategorized=true")
    status = await client.get("/budget-periods/2026-05/status", headers=AUTH)

    assert sorted(listed) == sorted(expected)
    assert status.json()["uncategorized"]["count"] == len(listed)
