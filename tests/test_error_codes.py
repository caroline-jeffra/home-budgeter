"""Each specific error code and status the routes answer with, and the field they name."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import MatchType, PeriodState
from tests.error_helpers import details_of, error_of
from tests.factories import (
    make_account,
    make_budget_period,
    make_card,
    make_category,
    make_rule,
    make_split,
    make_transaction,
    make_transfer_match,
)

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


def _fields(response: Any) -> list[list[str | int]]:
    return [issue["loc"] for issue in details_of(response)]


async def test_a_duplicate_account_name_or_iban_is_already_exists_naming_the_field(
    client: AsyncClient,
) -> None:
    body = {"name": "Savings", "iban": "NL01TEST0000000001", "bank_name": "abn_amro"}
    await client.post("/accounts", json=body, headers=AUTH)

    same_name = await client.post(
        "/accounts", json={**body, "iban": "NL01TEST0000000002"}, headers=AUTH
    )
    same_iban = await client.post("/accounts", json={**body, "name": "Other"}, headers=AUTH)

    assert [(r.status_code, error_of(r).code) for r in (same_name, same_iban)] == [
        (409, "already_exists"),
        (409, "already_exists"),
    ]
    assert (_fields(same_name), _fields(same_iban)) == ([["body", "name"]], [["body", "iban"]])


async def test_a_duplicate_category_member_rule_card_and_period_are_already_exists(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session, name="Food")
    category_id = category.id
    card = await make_card(session, identifier="410")
    account_id, member_id = card.account_id, card.household_member_id
    await make_budget_period(session, period="2026-05")
    await make_rule(session, category=category, match_token="albert heijn")
    await client.post("/household-members", json={"name": "Sam"}, headers=AUTH)

    responses = {
        "name": await client.post("/categories", json={"name": "Food"}, headers=AUTH),
        "member": await client.post("/household-members", json={"name": "Sam"}, headers=AUTH),
        "identifier": await client.post(
            f"/accounts/{account_id}/cards",
            json={"identifier": "410", "household_member_id": member_id},
            headers=AUTH,
        ),
        "match_token": await client.post(
            "/category-rules",
            json={"category_id": category_id, "match_token": "albert heijn"},
            headers=AUTH,
        ),
        "period": await client.post(
            "/budget-periods", json={"period": "2026-05", "expected_income_cents": 0}, headers=AUTH
        ),
    }

    for field, response in responses.items():
        assert (response.status_code, error_of(response).code) == (409, "already_exists"), field
        assert _fields(response)[0][-1] == ("name" if field == "member" else field)


async def test_a_renamed_category_taking_another_name_is_already_exists(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_category(session, name="Food")
    other = await make_category(session, name="Fun")

    response = await client.patch(f"/categories/{other.id}", json={"name": "Food"}, headers=AUTH)

    assert (response.status_code, error_of(response).code) == (409, "already_exists")
    assert _fields(response) == [["body", "name"]]


async def test_a_key_used_for_another_request_is_idempotency_key_reused(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    await session.commit()
    body = {
        "account_id": account.id,
        "booked_on": "2026-03-10",
        "amount_cents": -1,
        "description": "a",
    }
    headers = {**AUTH, "Idempotency-Key": "k-1"}
    await client.post("/transactions", json=body, headers=headers)

    response = await client.post(
        "/transactions", json={**body, "description": "b"}, headers=headers
    )

    assert (response.status_code, error_of(response).code) == (422, "idempotency_key_reused")


async def test_a_category_that_comes_into_use_during_a_delete_is_category_in_use(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    category = await make_category(session)

    async def refuse(*args: object) -> None:
        raise IntegrityError("DELETE", {}, Exception("fk"))

    monkeypatch.setattr(session, "commit", refuse)

    response = await client.delete(f"/categories/{category.id}", headers=AUTH)

    assert (response.status_code, error_of(response).code) == (409, "category_in_use")


async def test_period_refusals_say_closed_not_planned_or_out_of_order(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-04", state=PeriodState.CLOSED)
    await make_budget_period(session, period="2026-05", state=PeriodState.ACTIVE)
    await make_budget_period(session, period="2026-03", state=PeriodState.PLANNED)

    patched = await client.patch(
        "/budget-periods/2026-04", json={"expected_income_cents": 5}, headers=AUTH
    )
    deleted = await client.delete("/budget-periods/2026-05", headers=AUTH)
    activated = await client.post("/budget-periods/2026-05/activate", headers=AUTH)
    out_of_order = await client.post("/budget-periods/2026-03/activate", headers=AUTH)

    assert [
        (r.status_code, error_of(r).code) for r in (patched, deleted, activated, out_of_order)
    ] == [
        (409, "period_closed"),
        (409, "period_not_planned"),
        (409, "period_not_planned"),
        (409, "period_out_of_order"),
    ]


async def test_deleting_the_remainder_or_the_only_split_is_split_remainder_protected(
    client: AsyncClient, session: AsyncSession
) -> None:
    food = await make_category(session)
    plain = await make_transaction(session)
    only = await make_transaction(session, category_id=food.id)
    [remainder] = (await client.get(f"/transactions/{plain.id}/splits", headers=AUTH)).json()[
        "splits"
    ]
    [single] = (await client.get(f"/transactions/{only.id}/splits", headers=AUTH)).json()["splits"]

    first = await client.delete(f"/transactions/{plain.id}/splits/{remainder['id']}", headers=AUTH)
    second = await client.delete(f"/transactions/{only.id}/splits/{single['id']}", headers=AUTH)

    assert [(r.status_code, error_of(r).code) for r in (first, second)] == [
        (409, "split_remainder_protected")
    ] * 2


async def test_route_level_422s_are_invalid_request_naming_the_field(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(session, amount_cents=-1_000)
    await make_rule(session, category=category, match_token="x", match_type=MatchType.EXACT)

    combined = await client.get("/transactions?category_id=1&uncategorized=true", headers=AUTH)
    token = await client.post(
        "/category-rules",
        json={"category_id": category.id, "match_token": "SEPA 123456"},
        headers=AUTH,
    )
    wrong_sign = await client.post(
        f"/transactions/{row.id}/splits",
        json={"category_id": category.id, "amount_cents": 400},
        headers=AUTH,
    )
    negative = await client.post(
        "/budget-periods", json={"period": "2026-06", "expected_income_cents": -1}, headers=AUTH
    )

    for response, loc in [
        (combined, ["query", "uncategorized"]),
        (token, ["body", "match_token"]),
        (wrong_sign, ["body", "amount_cents"]),
        (negative, ["body", "expected_income_cents"]),
    ]:
        assert (response.status_code, error_of(response).code) == (422, "invalid_request")
        assert _fields(response) == [loc]


async def test_an_unknown_reference_names_the_field(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    await session.commit()

    response = await client.post(
        "/transactions",
        json={
            "account_id": account.id,
            "category_id": 999_999,
            "booked_on": "2026-03-10",
            "amount_cents": -100,
            "description": "x",
        },
        headers=AUTH,
    )

    assert (response.status_code, error_of(response).code) == (422, "unknown_reference")
    assert _fields(response) == [["body", "category_id"]]


async def test_categorizing_into_a_deactivated_category_is_category_inactive(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(session)
    archived = await client.patch(
        f"/categories/{category.id}", json={"archived": True}, headers=AUTH
    )
    assert archived.status_code == 200

    response = await client.patch(
        f"/transactions/{row.id}/category", json={"category_id": category.id}, headers=AUTH
    )

    assert (response.status_code, error_of(response).code) == (409, "category_inactive")


async def test_categorizing_a_split_row_is_transaction_split(
    client: AsyncClient, session: AsyncSession
) -> None:
    row = await make_transaction(session, amount_cents=-1_000)
    category = await make_category(session)
    other = await make_category(session)
    await make_split(session, row, amount_cents=-400, category_id=category.id)
    await make_split(session, row, amount_cents=-600, category_id=other.id)

    response = await client.patch(
        f"/transactions/{row.id}/category", json={"category_id": category.id}, headers=AUTH
    )

    assert (response.status_code, error_of(response).code) == (409, "transaction_split")


async def test_categorizing_a_matched_row_is_transfer_matched(
    client: AsyncClient, session: AsyncSession
) -> None:
    source = await make_transaction(session, amount_cents=-1_000)
    destination = await make_transaction(session, amount_cents=1_000)
    await make_transfer_match(session, source, destination)
    category = await make_category(session)

    response = await client.patch(
        f"/transactions/{source.id}/category", json={"category_id": category.id}, headers=AUTH
    )

    assert (response.status_code, error_of(response).code) == (409, "transfer_matched")
