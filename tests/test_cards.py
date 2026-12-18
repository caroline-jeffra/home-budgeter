"""Tests relating to the household member and card endpoints."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from tests.factories import make_account, make_card, make_household_member, make_transaction

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def test_member_create_then_list_round_trip(client: AsyncClient) -> None:
    for name in ("Robin", "Alex"):
        created = await client.post("/household-members", json={"name": name}, headers=AUTH)
        assert created.status_code == 201

    listed = await client.get("/household-members", headers=AUTH)

    assert listed.status_code == 200
    assert [member["name"] for member in listed.json()] == ["Alex", "Robin"]


async def test_duplicate_member_name_is_409(client: AsyncClient) -> None:
    await client.post("/household-members", json={"name": "Robin"}, headers=AUTH)

    second = await client.post("/household-members", json={"name": "Robin"}, headers=AUTH)

    assert second.status_code == 409


async def test_blank_member_name_is_422(client: AsyncClient) -> None:
    response = await client.post("/household-members", json={"name": ""}, headers=AUTH)

    assert response.status_code == 422


async def test_member_and_card_endpoints_require_auth(client: AsyncClient) -> None:
    assert (await client.get("/household-members")).status_code == 401
    assert (await client.post("/household-members", json={"name": "Leaked"})).status_code == 401
    assert (await client.get("/accounts/1/cards")).status_code == 401
    assert (await client.post("/accounts/1/cards", json={})).status_code == 401


async def test_card_create_then_list_round_trip(client: AsyncClient, session: AsyncSession) -> None:
    account = await make_account(session)
    member = await make_household_member(session)

    created = await client.post(
        f"/accounts/{account.id}/cards",
        json={"identifier": "410", "household_member_id": member.id},
        headers=AUTH,
    )

    assert created.status_code == 201
    assert created.json() == {
        "id": created.json()["id"],
        "account_id": account.id,
        "household_member_id": member.id,
        "identifier": "410",
        "linked_transactions": 0,
    }
    listed = await client.get(f"/accounts/{account.id}/cards", headers=AUTH)
    assert [card["identifier"] for card in listed.json()] == ["410"]


async def test_adding_a_card_links_its_already_imported_rows(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Rows imported before the card existed are linked; other rows are left alone."""
    account = await make_account(session)
    member = await make_household_member(session)
    other_card = await make_card(session, account, member, identifier="999")
    mine = [await make_transaction(session, account, card_identifier="410") for _ in range(2)]
    other_identifier = await make_transaction(
        session, account, card_identifier="999", card_id=other_card.id
    )
    no_card = await make_transaction(session, account)
    other_account = await make_transaction(session, card_identifier="410")

    created = await client.post(
        f"/accounts/{account.id}/cards",
        json={"identifier": "410", "household_member_id": member.id},
        headers=AUTH,
    )

    assert created.json()["linked_transactions"] == 2
    for row in (*mine, other_identifier, no_card, other_account):
        await session.refresh(row)
    assert [row.card_id for row in mine] == [created.json()["id"]] * 2
    assert other_identifier.card_id == other_card.id
    assert no_card.card_id is None
    assert other_account.card_id is None


async def test_duplicate_card_identifier_on_an_account_is_409(
    client: AsyncClient, session: AsyncSession
) -> None:
    card = await make_card(session, identifier="410")

    response = await client.post(
        f"/accounts/{card.account_id}/cards",
        json={"identifier": "410", "household_member_id": card.household_member_id},
        headers=AUTH,
    )

    assert response.status_code == 409


@pytest.mark.parametrize("identifier", ["", "41", "41000", "PAS410", "41 0"])
async def test_card_identifier_must_be_three_or_four_digits(
    client: AsyncClient, session: AsyncSession, identifier: str
) -> None:
    account = await make_account(session)
    member = await make_household_member(session)

    response = await client.post(
        f"/accounts/{account.id}/cards",
        json={"identifier": identifier, "household_member_id": member.id},
        headers=AUTH,
    )

    assert response.status_code == 422


async def test_card_for_an_unknown_account_or_member_is_404(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    member = await make_household_member(session)

    no_account = await client.post(
        "/accounts/999999/cards",
        json={"identifier": "410", "household_member_id": member.id},
        headers=AUTH,
    )
    no_member = await client.post(
        f"/accounts/{account.id}/cards",
        json={"identifier": "410", "household_member_id": 999999},
        headers=AUTH,
    )

    assert (no_account.status_code, no_member.status_code) == (404, 404)
    assert (await client.get("/accounts/999999/cards", headers=AUTH)).status_code == 404


async def test_transactions_report_their_card_and_transaction_date(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    card = await make_card(session, account, identifier="410")
    await make_transaction(session, account, card_identifier="410", card_id=card.id)

    listed = await client.get(f"/transactions?account_id={account.id}", headers=AUTH)

    (row,) = listed.json()["items"]
    assert (row["card_identifier"], row["card_id"]) == ("410", card.id)
    assert row["transacted_on"] == row["booked_on"]
