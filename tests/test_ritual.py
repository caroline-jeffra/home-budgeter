"""One walk through the monthly ritual, over HTTP; the queued imports run in-process."""

from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from tests.error_helpers import details_of
from tests.import_helpers import bytes_upload, upload_and_run

AUTH = {"Authorization": f"Bearer {settings.api_token}"}

HEADER = (
    "accountNumber,mutationcode,transactiondate,valuedate,startsaldo,endsaldo,amount,description"
)


def _line(day: str, start: str, end: str, amount: str, description: str) -> str:
    """One ABN AMRO CSV line, its balances chained by the caller."""
    return f"12345678,EUR,{day},{day},{start},{end},{amount},{description}"


def _ok(response: Response, status_code: int = 200) -> Any:
    """Asserts the status code, naming the body when it is wrong, and returns the JSON."""
    assert response.status_code == status_code, response.text
    return response.json() if status_code != 204 else None


async def _import(
    client: AsyncClient, session: AsyncSession, account_id: int, lines: list[str], name: str
) -> Any:
    """Uploads CSV lines under a header, runs the queued import and returns its result."""
    body = "\r\n".join([HEADER, *lines]).encode()
    response = await upload_and_run(client, session, account_id, bytes_upload(body, name))
    return _ok(response)


async def test_the_monthly_ritual_end_to_end(client: AsyncClient, session: AsyncSession) -> None:
    account = _ok(
        await client.post(
            "/accounts", json={"name": "Joint", "bank_name": "abn_amro"}, headers=AUTH
        ),
        201,
    )
    ids: dict[str, int] = {}
    for name, kind, recurring in (
        ("Salary", "income", False),
        ("Rent", "expense", True),
        ("Groceries", "expense", True),
        ("Savings", "expense", False),
    ):
        created = _ok(
            await client.post(
                "/categories",
                json={"name": name, "kind": kind, "is_recurring": recurring},
                headers=AUTH,
            ),
            201,
        )
        ids[name] = created["id"]

    # April was planned and run the same way: allocated to the cent, then activated.
    _ok(
        await client.post(
            "/budget-periods",
            json={"period": "2026-04", "expected_income_cents": 300_000},
            headers=AUTH,
        ),
        201,
    )
    for name, cents in (("Rent", 100_000), ("Groceries", 40_000), ("Savings", 160_000)):
        _ok(
            await client.put(
                f"/budget-periods/2026-04/allocations/{ids[name]}",
                json={"allocated_cents": cents},
                headers=AUTH,
            )
        )
    _ok(await client.post("/budget-periods/2026-04/activate", headers=AUTH))
    await _import(
        client,
        session,
        account["id"],
        [
            _line("20260401", "5000.00", "4000.00", "-1000.00", "Incasso Huur Appartement"),
            _line("20260410", "4000.00", "3955.00", "-45.00", "Albert Heijn Amsterdam"),
            _line("20260418", "3955.00", "3925.00", "-30.00", "Albert Heijn Amsterdam"),
            _line("20260425", "3925.00", "6925.00", "3000.00", "Salaris Werkgever BV"),
        ],
        "april.csv",
    )

    # Categorize last month. Confirming one grocery row teaches the other.
    listed = _ok(
        await client.get(
            f"/transactions?account_id={account['id']}&date_from=2026-04-01&date_to=2026-04-30",
            headers=AUTH,
        )
    )["items"]
    first_grocery, second_grocery = sorted(
        t["id"] for t in listed if t["description"] == "albert heijn amsterdam"
    )
    by_description = {t["description"]: t["id"] for t in listed}
    rent = _ok(
        await client.patch(
            f"/transactions/{by_description['huur appartement']}/category",
            json={"category_id": ids["Rent"]},
            headers=AUTH,
        )
    )
    groceries = _ok(
        await client.patch(
            f"/transactions/{first_grocery}/category",
            json={"category_id": ids["Groceries"]},
            headers=AUTH,
        )
    )
    salary = _ok(
        await client.patch(
            f"/transactions/{by_description['salaris werkgever']}/category",
            json={"category_id": ids["Salary"]},
            headers=AUTH,
        )
    )
    assert (rent["also_categorized"], groceries["also_categorized"]) == (0, 1)
    assert salary["rule_id"] is not None
    second = _ok(await client.get(f"/transactions?account_id={account['id']}", headers=AUTH))[
        "items"
    ]
    assert {t["id"]: t["category_id"] for t in second}[second_grocery] == ids["Groceries"]

    april = _ok(await client.get("/budget-periods/2026-04/status", headers=AUTH))
    assert april["state"] == "active"
    assert april["income"] == {
        "expected_cents": 300_000,
        "actual_cents": 300_000,
        "variance_cents": 0,
    }
    assert {e["name"]: (e["allocated_cents"], e["spent_cents"]) for e in april["envelopes"]} == {
        "Groceries": (40_000, 7_500),
        "Rent": (100_000, 100_000),
        "Savings": (160_000, 0),
    }
    assert april["uncategorized"] == {"count": 0, "inflow_cents": 0, "outflow_cents": 0}
    assert april["balanced"] is True

    # Plan next month: recurring allocations arrive pre-filled, income does not.
    may = _ok(
        await client.post(
            "/budget-periods",
            json={"period": "2026-05", "expected_income_cents": 300_000},
            headers=AUTH,
        ),
        201,
    )
    assert {a["category_id"]: a["allocated_cents"] for a in may["allocations"]} == {
        ids["Rent"]: 100_000,
        ids["Groceries"]: 40_000,
    }
    assert may["balanced"] is False
    refused = await client.post("/budget-periods/2026-05/activate", headers=AUTH)
    assert refused.status_code == 422
    assert details_of(refused)["difference_cents"] == 160_000
    _ok(
        await client.put(
            f"/budget-periods/2026-05/allocations/{ids['Savings']}",
            json={"allocated_cents": 160_000},
            headers=AUTH,
        )
    )
    activated = _ok(await client.post("/budget-periods/2026-05/activate", headers=AUTH))
    assert (activated["state"], activated["closed_periods"]) == ("active", ["2026-04"])
    listed_periods = _ok(await client.get("/budget-periods", headers=AUTH))
    assert [(p["period"], p["state"]) for p in listed_periods] == [
        ("2026-04", "closed"),
        ("2026-05", "active"),
    ]

    # Mid-month import: learned rules categorize what they know.
    imported = await _import(
        client,
        session,
        account["id"],
        [
            _line("20260501", "6925.00", "5925.00", "-1000.00", "Incasso Huur Appartement"),
            _line("20260510", "5925.00", "5875.00", "-50.00", "Albert Heijn Amsterdam"),
            _line("20260512", "5875.00", "5855.00", "-20.00", "Mystery Shop"),
        ],
        "may.csv",
    )
    assert (imported["inserted"], imported["categorized"]) == (3, 2)

    status = _ok(await client.get("/budget-periods/2026-05/status", headers=AUTH))
    assert {e["name"]: (e["allocated_cents"], e["spent_cents"]) for e in status["envelopes"]} == {
        "Groceries": (40_000, 5_000),
        "Rent": (100_000, 100_000),
        "Savings": (160_000, 0),
    }
    assert status["uncategorized"] == {"count": 1, "inflow_cents": 0, "outflow_cents": 2_000}
    assert status["income"] == {
        "expected_cents": 300_000,
        "actual_cents": 0,
        "variance_cents": -300_000,
    }
    assert (status["state"], status["balanced"], status["excluded_transfer_rows"]) == (
        "active",
        True,
        0,
    )
