"""Tests for a month's status report."""

from datetime import date
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Category, CategoryKind, PeriodState
from tests.error_helpers import error_of
from tests.factories import (
    make_account,
    make_budget_allocation,
    make_budget_period,
    make_category,
    make_split,
    make_transaction,
    make_transfer_match,
)

AUTH = {"Authorization": f"Bearer {settings.api_token}"}
MAY = date(2026, 5, 10)


async def _status(client: AsyncClient, key: str = "2026-05") -> dict[str, Any]:
    """GETs a month's status, asserts a 200 and returns the body."""
    response = await client.get(f"/budget-periods/{key}/status", headers=AUTH)
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


async def _spend(
    session: AsyncSession, category: Category | None, cents: int, on: date = MAY, **kwargs: Any
) -> None:
    """A transaction of `cents` (negative is money out) in `category` on a date."""
    await make_transaction(
        session,
        booked_on=on,
        amount_cents=cents,
        category_id=None if category is None else category.id,
        **kwargs,
    )


async def test_an_envelope_reports_allocated_spent_and_variance_with_refunds(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05")
    groceries = await make_category(session, name="Groceries")
    await make_budget_allocation(session, period, groceries, allocated_cents=20_000)
    await _spend(session, groceries, -5_000)
    await _spend(session, groceries, -3_000)
    await _spend(session, groceries, 1_000)

    body = await _status(client)

    assert body["envelopes"] == [
        {
            "category_id": groceries.id,
            "name": "Groceries",
            "allocated_cents": 20_000,
            "spent_cents": 7_000,
            "variance_cents": 13_000,
        }
    ]


async def test_an_envelope_with_spending_but_no_allocation_is_listed_and_overspent(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    fun = await make_category(session, name="Fun")
    await _spend(session, fun, -2_500)

    body = await _status(client)

    assert body["envelopes"] == [
        {
            "category_id": fun.id,
            "name": "Fun",
            "allocated_cents": 0,
            "spent_cents": 2_500,
            "variance_cents": -2_500,
        }
    ]


async def test_an_allocated_envelope_with_no_rows_is_listed_and_envelopes_sort_by_name(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05")
    zoo = await make_category(session, name="Zoo")
    ant = await make_category(session, name="Ants")
    await make_budget_allocation(session, period, zoo, allocated_cents=100)
    await _spend(session, ant, -50)

    body = await _status(client)

    assert [(e["name"], e["allocated_cents"], e["spent_cents"]) for e in body["envelopes"]] == [
        ("Ants", 0, 50),
        ("Zoo", 100, 0),
    ]


async def test_income_is_reported_against_the_expected_income(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05", expected_income_cents=130_000)
    salary = await make_category(session, kind=CategoryKind.INCOME)
    await _spend(session, salary, 100_000)
    await _spend(session, salary, 20_000)

    body = await _status(client)

    assert body["income"] == {
        "expected_cents": 130_000,
        "actual_cents": 120_000,
        "variance_cents": -10_000,
    }
    assert body["envelopes"] == []


async def test_uncategorized_rows_are_grouped_by_direction(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    await _spend(session, None, -1_000)
    await _spend(session, None, -250)
    await _spend(session, None, 4_000)

    body = await _status(client)

    assert body["uncategorized"] == {"count": 3, "inflow_cents": 4_000, "outflow_cents": 1_250}


async def test_transfer_rows_are_excluded_from_every_figure_and_counted_once(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    saving = await make_category(session, name="Between accounts", kind=CategoryKind.TRANSFER)
    food = await make_category(session, name="Food")
    account = await make_account(session)
    in_category = await make_transaction(
        session, account, booked_on=MAY, amount_cents=-9_000, category_id=saving.id
    )
    out_of_pair = await make_transaction(
        session, account, booked_on=MAY, amount_cents=-4_000, category_id=food.id
    )
    into_pair = await make_transaction(session, account, booked_on=MAY, amount_cents=4_000)
    await make_transfer_match(session, out_of_pair, into_pair)
    both = await make_transaction(
        session, account, booked_on=MAY, amount_cents=-700, category_id=saving.id
    )
    await make_transfer_match(session, both, in_category)
    await _spend(session, food, -300)

    body = await _status(client)

    assert body["excluded_transfer_rows"] == 4
    assert [(e["name"], e["spent_cents"]) for e in body["envelopes"]] == [("Food", 300)]
    assert body["uncategorized"] == {"count": 0, "inflow_cents": 0, "outflow_cents": 0}
    assert body["income"]["actual_cents"] == 0


async def test_a_matched_uncategorized_row_is_left_out_of_the_uncategorized_group(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    account = await make_account(session)
    sent = await make_transaction(session, account, booked_on=MAY, amount_cents=-500)
    received = await make_transaction(session, account, booked_on=MAY, amount_cents=500)
    await make_transfer_match(session, sent, received)
    await _spend(session, None, -100)

    body = await _status(client)

    assert body["uncategorized"] == {"count": 1, "inflow_cents": 0, "outflow_cents": 100}
    assert body["excluded_transfer_rows"] == 2


async def test_a_row_belongs_to_the_month_it_was_transacted_in(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    food = await make_category(session, name="Food")
    booked_late = await make_transaction(
        session,
        booked_on=date(2026, 6, 2),
        transacted_on=date(2026, 5, 30),
        amount_cents=-100,
        category_id=food.id,
    )
    booked_early = await make_transaction(
        session,
        booked_on=date(2026, 5, 31),
        transacted_on=date(2026, 6, 1),
        amount_cents=-10_000,
        category_id=food.id,
    )
    assert (booked_late.transacted_on, booked_early.transacted_on) == (
        date(2026, 5, 30),
        date(2026, 6, 1),
    )
    for edge, cents in ((date(2026, 5, 1), -20), (date(2026, 5, 31), -3), (date(2026, 4, 30), -9)):
        await _spend(session, food, cents, edge)

    body = await _status(client)

    assert body["envelopes"][0]["spent_cents"] == 123


async def test_balanced_reports_whether_allocations_equal_expected_income(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05", expected_income_cents=10_000)
    await make_budget_allocation(session, period, allocated_cents=9_000)

    unbalanced = await _status(client)
    await make_budget_allocation(session, period, allocated_cents=1_000)
    balanced = await _status(client)

    assert (unbalanced["balanced"], unbalanced["allocated_total_cents"]) == (False, 9_000)
    assert (balanced["balanced"], balanced["allocated_total_cents"]) == (True, 10_000)


async def test_a_planned_period_has_a_status(client: AsyncClient, session: AsyncSession) -> None:
    await make_budget_period(session, period="2026-05", state=PeriodState.PLANNED)

    body = await _status(client)

    assert (body["period"], body["state"]) == ("2026-05", "planned")


async def test_a_closed_month_reflects_a_late_categorization(
    client: AsyncClient, session: AsyncSession
) -> None:
    period = await make_budget_period(session, period="2026-05", state=PeriodState.CLOSED)
    food = await make_category(session, name="Food")
    await make_budget_allocation(session, period, food, allocated_cents=1_000)
    late = await make_transaction(session, booked_on=MAY, amount_cents=-400)
    assert (await _status(client))["uncategorized"]["count"] == 1

    patched = await client.patch(
        f"/transactions/{late.id}/category",
        json={"category_id": food.id, "learn": False},
        headers=AUTH,
    )

    assert patched.status_code == 200
    body = await _status(client)
    assert body["state"] == "closed"
    assert body["uncategorized"]["count"] == 0
    assert body["envelopes"][0]["spent_cents"] == 400


async def test_an_unknown_period_is_404_and_a_malformed_one_422(client: AsyncClient) -> None:
    assert (await client.get("/budget-periods/2030-01/status", headers=AUTH)).status_code == 404
    assert (await client.get("/budget-periods/2026-13/status", headers=AUTH)).status_code == 422


async def test_status_requires_auth(client: AsyncClient) -> None:
    assert (await client.get("/budget-periods/2026-05/status")).status_code == 401


async def test_a_row_split_across_two_envelopes_counts_in_each(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    food = await make_category(session, name="Food")
    fun = await make_category(session, name="Fun")
    row = await make_transaction(session, booked_on=MAY, amount_cents=-1_000)
    await make_split(session, row, amount_cents=-400, category_id=food.id)
    await make_split(session, row, amount_cents=-600, category_id=fun.id)

    body = await _status(client)

    assert [(e["name"], e["spent_cents"]) for e in body["envelopes"]] == [
        ("Food", 400),
        ("Fun", 600),
    ]
    assert body["uncategorized"] == {"count": 0, "inflow_cents": 0, "outflow_cents": 0}


async def test_a_remainder_counts_as_uncategorized_with_its_own_amount(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    food = await make_category(session, name="Food")
    row = await make_transaction(session, booked_on=MAY, amount_cents=-1_000)
    await make_split(session, row, amount_cents=-400, category_id=food.id)
    await make_split(session, row, amount_cents=-600)

    body = await _status(client)

    assert [(e["name"], e["spent_cents"]) for e in body["envelopes"]] == [("Food", 400)]
    assert body["uncategorized"] == {"count": 1, "inflow_cents": 0, "outflow_cents": 600}


async def test_a_split_in_a_transfer_category_is_excluded_and_the_rest_counts(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    transfer = await make_category(session, name="Between", kind=CategoryKind.TRANSFER)
    food = await make_category(session, name="Food")
    row = await make_transaction(session, booked_on=MAY, amount_cents=-1_000)
    await make_split(session, row, amount_cents=-300, category_id=transfer.id)
    await make_split(session, row, amount_cents=-700, category_id=food.id)

    body = await _status(client)

    assert [(e["name"], e["spent_cents"]) for e in body["envelopes"]] == [("Food", 700)]
    assert body["excluded_transfer_rows"] == 1
    assert body["uncategorized"]["count"] == 0


async def test_an_exact_match_is_excluded_and_both_rows_are_counted(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    sent = await make_transaction(session, booked_on=MAY, amount_cents=-50_000)
    received = await make_transaction(session, booked_on=MAY, amount_cents=50_000)
    await make_transfer_match(session, sent, received)

    body = await _status(client)

    assert body["envelopes"] == []
    assert body["income"]["actual_cents"] == 0
    assert body["uncategorized"] == {"count": 0, "inflow_cents": 0, "outflow_cents": 0}
    assert body["excluded_transfer_rows"] == 2


async def test_a_gap_counts_in_its_category_and_the_rest_of_both_rows_is_excluded(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    fees = await make_category(session, name="Fees")
    account = await make_account(session)
    other = await make_account(session)
    sent = await make_transaction(session, account, booked_on=MAY, amount_cents=-50_000)
    received = await make_transaction(session, other, booked_on=MAY, amount_cents=49_850)

    response = await client.post(
        "/transfer-matches",
        json={"source_id": sent.id, "destination_id": received.id, "gap_category_id": fees.id},
        headers=AUTH,
    )
    assert response.status_code == 201
    body = await _status(client)

    assert [(e["name"], e["spent_cents"]) for e in body["envelopes"]] == [("Fees", 150)]
    assert body["uncategorized"] == {"count": 0, "inflow_cents": 0, "outflow_cents": 0}
    assert body["excluded_transfer_rows"] == 2


async def test_splits_of_a_matched_row_cannot_be_written(
    client: AsyncClient, session: AsyncSession
) -> None:
    food = await make_category(session)
    sent = await make_transaction(session, booked_on=MAY, amount_cents=-500)
    received = await make_transaction(session, booked_on=MAY, amount_cents=500)
    match = await make_transfer_match(session, sent, received)
    [split] = (await client.get(f"/transactions/{sent.id}/splits", headers=AUTH)).json()["splits"]
    base = f"/transactions/{sent.id}/splits"

    carve = await client.post(
        base, json={"category_id": food.id, "amount_cents": -100}, headers=AUTH
    )
    edit = await client.patch(f"{base}/{split['id']}", json={"category_id": food.id}, headers=AUTH)
    delete = await client.delete(f"{base}/{split['id']}", headers=AUTH)

    assert [r.status_code for r in (carve, edit, delete)] == [409, 409, 409]
    assert "transfer match" in error_of(carve).message
    shown = (await client.get(base, headers=AUTH)).json()
    assert shown["transfer_match_id"] == match.id
