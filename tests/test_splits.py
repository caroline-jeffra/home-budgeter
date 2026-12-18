"""Tests for the split endpoints: carve, edit and delete, with the remainder holding the rest."""

from datetime import datetime
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import CategorizedBy, Transaction
from tests.error_helpers import error_of
from tests.factories import (
    make_category,
    make_rule,
    make_split,
    make_transaction,
)

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


def _url(row: Transaction | int, split_id: int | None = None) -> str:
    row_id = row if isinstance(row, int) else row.id
    base = f"/transactions/{row_id}/splits"
    return base if split_id is None else f"{base}/{split_id}"


def _shape(body: dict[str, Any]) -> list[tuple[int | None, int]]:
    """The splits as (category_id, amount_cents), the remainder last."""
    return [(s["category_id"], s["amount_cents"]) for s in body["splits"]]


async def _two_splits(session: AsyncSession, amount: int = -1_000) -> tuple[Transaction, int, int]:
    """A row with a categorized split of 40% and a remainder of 60%; returns both split ids."""
    food = await make_category(session)
    row = await make_transaction(session, amount_cents=amount)
    categorized = await make_split(session, row, amount_cents=amount * 4 // 10, category_id=food.id)
    remainder = await make_split(session, row, amount_cents=amount - amount * 4 // 10)
    return row, categorized.id, remainder.id


def _ok(response: Response, code: int = 200) -> dict[str, Any]:
    assert response.status_code == code, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_get_reads_the_transaction_with_its_splits(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, remainder = await _two_splits(session)

    body = _ok(await client.get(_url(row), headers=AUTH))

    assert body["transaction"]["id"] == row.id
    assert body["transfer_match_id"] is None
    assert [(s["id"], s["is_remainder"], s["amount_cents"]) for s in body["splits"]] == [
        (categorized, False, -400),
        (remainder, True, -600),
    ]
    assert body["splits"][0].keys() == {"id", "category_id", "amount_cents", "is_remainder"}


async def test_post_carves_a_split_out_of_an_uncategorized_rows_remainder(
    client: AsyncClient, session: AsyncSession
) -> None:
    food = await make_category(session)
    row = await make_transaction(session, amount_cents=-1_000)

    body = _ok(
        await client.post(
            _url(row), json={"category_id": food.id, "amount_cents": -400}, headers=AUTH
        ),
        201,
    )

    assert _shape(body) == [(None, -600), (food.id, -400)]
    assert body["transaction"]["category_id"] is None
    assert body["transaction"]["categorized_by"] == "manual"


async def test_carving_the_whole_remainder_leaves_one_categorized_split(
    client: AsyncClient, session: AsyncSession
) -> None:
    food = await make_category(session)
    row = await make_transaction(session, amount_cents=-1_000)

    body = _ok(
        await client.post(
            _url(row), json={"category_id": food.id, "amount_cents": -1_000}, headers=AUTH
        ),
        201,
    )

    assert _shape(body) == [(food.id, -1_000)]
    assert body["transaction"]["category_id"] == food.id


async def test_lowering_a_split_moves_the_difference_to_the_remainder(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, _ = await _two_splits(session)

    body = _ok(
        await client.patch(_url(row, categorized), json={"amount_cents": -300}, headers=AUTH)
    )

    assert [s["amount_cents"] for s in body["splits"]] == [-300, -700]


async def test_lowering_a_categorized_rows_only_split_creates_the_remainder(
    client: AsyncClient, session: AsyncSession
) -> None:
    food = await make_category(session)
    row = await make_transaction(session, amount_cents=-1_000, category_id=food.id)
    [split] = _ok(await client.get(_url(row), headers=AUTH))["splits"]

    body = _ok(
        await client.patch(_url(row, split["id"]), json={"amount_cents": -700}, headers=AUTH)
    )

    assert _shape(body) == [(food.id, -700), (None, -300)]
    assert body["transaction"]["category_id"] is None


async def test_raising_a_split_eats_the_remainder(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, _ = await _two_splits(session)

    body = _ok(
        await client.patch(_url(row, categorized), json={"amount_cents": -500}, headers=AUTH)
    )

    assert [s["amount_cents"] for s in body["splits"]] == [-500, -500]


async def test_a_remainder_that_reaches_zero_is_deleted(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, _ = await _two_splits(session)

    body = _ok(
        await client.patch(_url(row, categorized), json={"amount_cents": -1_000}, headers=AUTH)
    )

    assert [(s["amount_cents"], s["is_remainder"]) for s in body["splits"]] == [(-1_000, False)]
    assert body["transaction"]["category_id"] == body["splits"][0]["category_id"]


async def test_raising_beyond_the_remainder_is_422_naming_the_shortfall(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, _ = await _two_splits(session)

    response = await client.patch(
        _url(row, categorized), json={"amount_cents": -1_200}, headers=AUTH
    )

    assert response.status_code == 422
    assert "600 cents" in error_of(response).message
    assert "short by 200" in error_of(response).message
    after = _ok(await client.get(_url(row), headers=AUTH))
    assert [s["amount_cents"] for s in after["splits"]] == [-400, -600]


async def test_raising_a_row_with_no_remainder_names_the_shortfall(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, _ = await _two_splits(session)
    other = await make_category(session)
    await client.patch(_url(row, categorized), json={"amount_cents": -900}, headers=AUTH)
    carved = _ok(
        await client.post(
            _url(row), json={"category_id": other.id, "amount_cents": -100}, headers=AUTH
        ),
        201,
    )
    assert not [s for s in carved["splits"] if s["is_remainder"]]

    response = await client.patch(_url(row, categorized), json={"amount_cents": -950}, headers=AUTH)

    assert response.status_code == 422
    assert "0 cents" in error_of(response).message
    assert "short by 50" in error_of(response).message


async def test_giving_the_remainder_a_category_makes_it_an_ordinary_split(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, _, remainder = await _two_splits(session)
    fun = await make_category(session)

    body = _ok(await client.patch(_url(row, remainder), json={"category_id": fun.id}, headers=AUTH))

    assert not [s for s in body["splits"] if s["is_remainder"]]
    assert [s["amount_cents"] for s in body["splits"]] == [-400, -600]
    assert body["transaction"]["category_id"] is None


async def test_the_remainders_amount_cannot_be_edited(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, _, remainder = await _two_splits(session)

    response = await client.patch(_url(row, remainder), json={"amount_cents": -500}, headers=AUTH)

    assert response.status_code == 422
    assert "remainder" in error_of(response).message


async def test_deleting_a_split_moves_its_amount_to_the_remainder(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, _ = await _two_splits(session)

    body = _ok(await client.delete(_url(row, categorized), headers=AUTH))

    assert _shape(body) == [(None, -1_000)]
    assert body["transaction"]["category_id"] is None


async def test_deleting_a_split_creates_the_remainder_when_there_is_none(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, _ = await _two_splits(session)
    fun = await make_category(session)
    await client.patch(_url(row, categorized), json={"amount_cents": -1_000}, headers=AUTH)
    await client.patch(_url(row, categorized), json={"amount_cents": -600}, headers=AUTH)
    carved = _ok(
        await client.post(
            _url(row), json={"category_id": fun.id, "amount_cents": -400}, headers=AUTH
        ),
        201,
    )
    assert not carved["splits"][-1]["is_remainder"]

    body = _ok(await client.delete(_url(row, carved["splits"][-1]["id"]), headers=AUTH))

    assert [(s["amount_cents"], s["is_remainder"]) for s in body["splits"]] == [
        (-600, False),
        (-400, True),
    ]


async def test_the_remainder_cannot_be_deleted(client: AsyncClient, session: AsyncSession) -> None:
    row, _, remainder = await _two_splits(session)

    response = await client.delete(_url(row, remainder), headers=AUTH)

    assert response.status_code == 409


async def test_a_transactions_only_split_cannot_be_deleted(
    client: AsyncClient, session: AsyncSession
) -> None:
    food = await make_category(session)
    row = await make_transaction(session, category_id=food.id)
    [split] = _ok(await client.get(_url(row), headers=AUTH))["splits"]

    response = await client.delete(_url(row, split["id"]), headers=AUTH)

    assert response.status_code == 409


async def test_post_with_no_remainder_is_422(client: AsyncClient, session: AsyncSession) -> None:
    food = await make_category(session)
    fun = await make_category(session)
    row = await make_transaction(session, amount_cents=-1_000, category_id=food.id)

    response = await client.post(
        _url(row), json={"category_id": fun.id, "amount_cents": -400}, headers=AUTH
    )

    assert response.status_code == 422
    assert "lower a split first" in error_of(response).message


async def test_post_beyond_the_remainder_is_422_naming_the_shortfall(
    client: AsyncClient, session: AsyncSession
) -> None:
    food = await make_category(session)
    row = await make_transaction(session, amount_cents=-1_000)

    response = await client.post(
        _url(row), json={"category_id": food.id, "amount_cents": -1_100}, headers=AUTH
    )

    assert response.status_code == 422
    assert "short by 100" in error_of(response).message


async def test_a_body_with_an_extra_field_is_422(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, _ = await _two_splits(session)
    food = await make_category(session)

    carve = await client.post(
        _url(row),
        json={"category_id": food.id, "amount_cents": -100, "note": "x"},
        headers=AUTH,
    )
    edit = await client.patch(
        _url(row, categorized), json={"amount_cents": -100, "note": "x"}, headers=AUTH
    )

    assert (carve.status_code, edit.status_code) == (422, 422)


async def test_an_edit_needs_a_field_and_neither_may_be_null(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, _ = await _two_splits(session)

    for body in ({}, {"category_id": None}, {"amount_cents": None}):
        response = await client.patch(_url(row, categorized), json=body, headers=AUTH)
        assert response.status_code == 422, body


async def test_a_zero_or_wrongly_signed_amount_is_422_naming_the_sign(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, _ = await _two_splits(session)
    food = await make_category(session)
    inflow = await make_transaction(session, amount_cents=1_000)

    for amount in (0, 100):
        carve = await client.post(
            _url(row), json={"category_id": food.id, "amount_cents": amount}, headers=AUTH
        )
        edit = await client.patch(
            _url(row, categorized), json={"amount_cents": amount}, headers=AUTH
        )
        assert (carve.status_code, edit.status_code) == (422, 422), amount
        assert "negative" in error_of(carve).message
    wrong = await client.post(
        _url(inflow), json={"category_id": food.id, "amount_cents": -100}, headers=AUTH
    )
    assert wrong.status_code == 422
    assert "positive" in error_of(wrong).message


async def test_a_deactivated_category_is_409(client: AsyncClient, session: AsyncSession) -> None:
    retired = await make_category(session, archived_at=datetime(2026, 5, 1))
    row, categorized, _ = await _two_splits(session)

    carve = await client.post(
        _url(row), json={"category_id": retired.id, "amount_cents": -100}, headers=AUTH
    )
    edit = await client.patch(
        _url(row, categorized), json={"category_id": retired.id}, headers=AUTH
    )

    assert (carve.status_code, edit.status_code) == (409, 409)


async def test_unknown_things_are_404_in_the_documented_order(
    client: AsyncClient, session: AsyncSession
) -> None:
    row, categorized, _ = await _two_splits(session)
    _, other_split, _ = await _two_splits(session)

    assert (await client.get(_url(999_999), headers=AUTH)).status_code == 404
    unknown_row = await client.post(
        _url(999_999), json={"category_id": 999_998, "amount_cents": -1}, headers=AUTH
    )
    assert "transaction" in error_of(unknown_row).message
    unknown_split = await client.patch(
        _url(row, 999_999), json={"category_id": 999_998}, headers=AUTH
    )
    assert "split" in error_of(unknown_split).message
    unknown_category = await client.patch(
        _url(row, categorized), json={"category_id": 999_998}, headers=AUTH
    )
    assert "category" in error_of(unknown_category).message
    assert (await client.delete(_url(row, 999_999), headers=AUTH)).status_code == 404
    # A split of another row is not found under this one.
    assert (
        await client.patch(_url(row, other_split), json={"amount_cents": -1}, headers=AUTH)
    ).status_code == 404
    assert (await client.delete(_url(row, other_split), headers=AUTH)).status_code == 404


async def test_the_endpoints_require_auth(client: AsyncClient) -> None:
    assert (await client.get(_url(1))).status_code == 401
    assert (await client.post(_url(1), json={})).status_code == 401
    assert (await client.patch(_url(1, 1), json={})).status_code == 401
    assert (await client.delete(_url(1, 1))).status_code == 401


async def test_one_categorized_split_becomes_two_end_to_end(
    client: AsyncClient, session: AsyncSession
) -> None:
    food = await make_category(session)
    fun = await make_category(session)
    row = await make_transaction(session, amount_cents=-1_000, description="albert heijn")
    categorized = await client.patch(
        f"/transactions/{row.id}/category",
        json={"category_id": food.id, "learn": False},
        headers=AUTH,
    )
    assert categorized.json()["category_id"] == food.id
    [split] = _ok(await client.get(_url(row), headers=AUTH))["splits"]

    lowered = _ok(
        await client.patch(_url(row, split["id"]), json={"amount_cents": -700}, headers=AUTH)
    )
    assert lowered["transaction"]["category_id"] is None
    remainder = [s for s in lowered["splits"] if s["is_remainder"]]
    assert [s["amount_cents"] for s in remainder] == [-300]
    carved = _ok(
        await client.post(
            _url(row), json={"category_id": fun.id, "amount_cents": -300}, headers=AUTH
        ),
        201,
    )

    assert _shape(carved) == [(food.id, -700), (fun.id, -300)]
    assert carved["transaction"]["category_id"] is None
    assert carved["transaction"]["categorized_by"] == CategorizedBy.MANUAL
    refused = await client.patch(
        f"/transactions/{row.id}/category", json={"category_id": food.id}, headers=AUTH
    )
    assert refused.status_code == 409


async def test_the_rule_run_skips_a_row_with_two_splits(
    client: AsyncClient, session: AsyncSession
) -> None:
    food = await make_category(session)
    await make_rule(session, match_token="albert heijn")
    divided = await make_transaction(session, description="albert heijn", amount_cents=-1_000)
    await client.post(
        _url(divided), json={"category_id": food.id, "amount_cents": -400}, headers=AUTH
    )
    whole = await make_transaction(session, description="albert heijn", amount_cents=-500)

    applied = _ok(await client.post("/category-rules/apply", headers=AUTH))

    assert applied["categorized"] == 1
    kept = _ok(await client.get(_url(divided), headers=AUTH))
    assert _shape(kept) == [(None, -600), (food.id, -400)]
    assert _ok(await client.get(_url(whole), headers=AUTH))["transaction"]["category_id"]
