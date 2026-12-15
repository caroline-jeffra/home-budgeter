"""Cursor paging on the three lists: every row once and in order, and strict cursors."""

import base64
import json
from datetime import date
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import ImportJobStatus
from app.pagination import (
    IMPORT_JOBS,
    MAX_CURSOR_LENGTH,
    TRANSACTIONS,
    TRANSFER_MATCHES,
    encode_cursor,
)
from app.schemas import MAX_ID
from tests.error_helpers import details_of, error_of
from tests.factories import (
    make_account,
    make_category,
    make_import_job,
    make_split,
    make_transaction,
    make_transfer_match,
)

AUTH = {"Authorization": f"Bearer {settings.api_token}"}
ERROR = {"status": 422, "code": "csv_format", "message": "bad", "details": None}


async def _walk(client: AsyncClient, path: str, params: dict[str, Any], size: int = 2) -> list[int]:
    """Follows `next_cursor` page by page, asserting each page is within `size`."""
    ids: list[int] = []
    cursor: str | None = None
    for _ in range(50):
        query = {**params, "limit": size, **({} if cursor is None else {"cursor": cursor})}
        response = await client.get(path, params=query, headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"items", "next_cursor"}
        assert len(body["items"]) <= size
        ids += [item["id"] for item in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            return ids
    raise AssertionError("the walk never ended")


async def _all(client: AsyncClient, path: str, params: dict[str, Any]) -> list[int]:
    response = await client.get(path, params={**params, "limit": 1000}, headers=AUTH)
    assert response.json()["next_cursor"] is None
    return [item["id"] for item in response.json()["items"]]


# ---- transactions -------------------------------------------------------------------------


async def _transactions(session: AsyncSession) -> dict[str, Any]:
    mine, other = await make_account(session), await make_account(session)
    food, fun = await make_category(session), await make_category(session)
    rows = []
    # Several rows share each booked_on, so the id has to break ties.
    for booked, account, category in [
        (date(2026, 3, 10), mine, food),
        (date(2026, 3, 10), other, fun),
        (date(2026, 3, 10), mine, None),
        (date(2026, 3, 10), mine, food),
        (date(2026, 3, 9), other, None),
        (date(2026, 3, 9), mine, fun),
        (date(2026, 4, 1), mine, None),
        (date(2026, 4, 1), other, food),
        (date(2026, 3, 31), mine, None),
    ]:
        rows.append(
            await make_transaction(
                session,
                account,
                booked_on=booked,
                transacted_on=booked,
                category_id=None if category is None else category.id,
            )
        )
    divided = await make_transaction(session, mine, booked_on=date(2026, 3, 10))
    await make_split(session, divided, amount_cents=-250, category_id=food.id)
    await make_split(session, divided, amount_cents=-1_000)
    return {"mine": mine.id, "food": food.id, "rows": [*rows, divided]}


async def test_walking_the_transactions_reaches_every_row_once_in_order(
    client: AsyncClient, session: AsyncSession
) -> None:
    data = await _transactions(session)
    everything = sorted(data["rows"], key=lambda r: (r.booked_on, r.id), reverse=True)
    filters: list[dict[str, Any]] = [
        {},
        {"account_id": data["mine"]},
        {"date_from": "2026-03-10"},
        {"date_to": "2026-03-10"},
        {"date_from": "2026-03-09", "date_to": "2026-03-31"},
        {"category_id": data["food"]},
        {"uncategorized": "true"},
        {"period": "2026-03"},
        {"account_id": data["mine"], "category_id": data["food"], "date_from": "2026-03-01"},
        {"period": "2026-03", "uncategorized": "true", "account_id": data["mine"]},
    ]

    assert await _walk(client, "/transactions", {}) == [row.id for row in everything]
    for params in filters:
        walked = await _walk(client, "/transactions", params)
        assert walked == await _all(client, "/transactions", params), params
        assert len(walked) == len(set(walked)), params
    assert len(await _walk(client, "/transactions", {"date_from": "2026-03-10"})) >= 6


async def test_a_page_size_that_changes_mid_walk_still_continues(
    client: AsyncClient, session: AsyncSession
) -> None:
    data = await _transactions(session)
    first = (await client.get("/transactions", params={"limit": 2}, headers=AUTH)).json()
    second = (
        await client.get(
            "/transactions", params={"limit": 5, "cursor": first["next_cursor"]}, headers=AUTH
        )
    ).json()

    expected = sorted(data["rows"], key=lambda r: (r.booked_on, r.id), reverse=True)
    got = [item["id"] for item in first["items"] + second["items"]]
    assert got == [row.id for row in expected][:7]


async def test_an_empty_page_has_no_next_cursor(client: AsyncClient) -> None:
    body = (await client.get("/transactions", headers=AUTH)).json()

    assert body == {"items": [], "next_cursor": None}


async def test_a_full_last_page_has_no_next_cursor(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_transaction(session)
    await make_transaction(session)

    body = (await client.get("/transactions", params={"limit": 2}, headers=AUTH)).json()

    assert (len(body["items"]), body["next_cursor"]) == (2, None)


# ---- import jobs --------------------------------------------------------------------------


async def test_walking_the_import_jobs_reaches_every_job_once_newest_first(
    client: AsyncClient, session: AsyncSession
) -> None:
    mine = await make_account(session)
    jobs = []
    for index in range(7):
        failed = index % 3 == 0
        jobs.append(
            await make_import_job(
                session,
                mine if index % 2 else None,
                **(
                    {"status": ImportJobStatus.FAILED, "raw_bytes": None, "error": ERROR}
                    if failed
                    else {}
                ),
            )
        )
    newest_first = [job.id for job in reversed(jobs)]

    assert await _walk(client, "/import-jobs", {}) == newest_first
    job_filters: list[dict[str, Any]] = [
        {"status": "failed"},
        {"account_id": mine.id},
        {"status": "queued", "account_id": mine.id},
    ]
    for params in job_filters:
        walked = await _walk(client, "/import-jobs", params)
        assert walked == await _all(client, "/import-jobs", params)
        assert walked == sorted(walked, reverse=True)


# ---- transfer matches ---------------------------------------------------------------------


async def test_walking_the_transfer_matches_reaches_every_match_once_oldest_first(
    client: AsyncClient, session: AsyncSession
) -> None:
    a, b, c = await make_account(session), await make_account(session), await make_account(session)
    matches = []
    for source_account, destination_account in [(a, b), (a, c), (b, c), (c, a), (b, a)]:
        out = await make_transaction(session, source_account, amount_cents=-100)
        into = await make_transaction(session, destination_account, amount_cents=100)
        matches.append(await make_transfer_match(session, out, into))

    assert await _walk(client, "/transfer-matches", {}) == [m.id for m in matches]
    for params in [
        {"account_id": a.id},
        {"account_id": c.id},
        {"transaction_id": matches[1].source_id},
        {"transaction_id": matches[3].destination_id, "account_id": a.id},
    ]:
        walked = await _walk(client, "/transfer-matches", params)
        assert walked == await _all(client, "/transfer-matches", params), params
        assert walked == sorted(walked)


async def test_reading_a_match_gives_200_and_a_missing_one_not_found(
    client: AsyncClient, session: AsyncSession
) -> None:
    match = await make_transfer_match(session)

    found = await client.get(f"/transfer-matches/{match.id}", headers=AUTH)
    missing = await client.get("/transfer-matches/999999", headers=AUTH)

    assert (found.status_code, found.json()["id"]) == (200, match.id)
    assert (missing.status_code, error_of(missing).code) == (404, "not_found")


# ---- cursors ------------------------------------------------------------------------------


def _raw(payload: Any) -> str:
    text = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _good(list_name: str, keyset: list[Any], filters: dict[str, Any]) -> dict[str, Any]:
    """A cursor payload decoded from the codec, to be tampered with."""
    cursor = encode_cursor(list_name, tuple(keyset), filters)
    padded = cursor + "=" * (-len(cursor) % 4)
    payload: dict[str, Any] = json.loads(base64.urlsafe_b64decode(padded))
    return payload


TX_FILTERS = {
    "account_id": None,
    "date_from": None,
    "date_to": None,
    "category_id": None,
    "uncategorized": False,
    "period": None,
}
JOB_FILTERS = {"status": None, "account_id": None}
MATCH_FILTERS = {"transaction_id": None, "account_id": None}
LISTS: dict[str, tuple[str, list[Any], dict[str, Any]]] = {
    TRANSACTIONS: ("/transactions", ["2026-03-10", 5], TX_FILTERS),
    IMPORT_JOBS: ("/import-jobs", [5], JOB_FILTERS),
    TRANSFER_MATCHES: ("/transfer-matches", [5], MATCH_FILTERS),
}


def _tampered(name: str) -> dict[str, str]:
    """Every malformed or mismatched cursor for a list, by what is wrong with it."""
    _, keyset, filters = LISTS[name]
    good = _good(name, keyset, filters)
    other = next(other for other in LISTS if other != name)
    bad_key = ["2026-13-45", 5] if name == TRANSACTIONS else [0]
    cursors = {
        "not base64": "!!!not-base64!!!",
        "padded": _raw(good) + "=",
        "empty": "",
        "bad json": _raw("{not json"),
        "not an object": _raw([1, 2]),
        "extra key": _raw({**good, "x": 1}),
        "missing key": _raw({k: v for k, v in good.items() if k != "f"}),
        "wrong version": _raw({**good, "v": 2}),
        "boolean version": _raw({**good, "v": True}),
        "wrong list": _raw({**good, "l": other}),
        "wrong keyset length": _raw({**good, "k": [*keyset, 1]}),
        "bad key": _raw({**good, "k": bad_key}),
        "id over MAX_ID": _raw({**good, "k": [*keyset[:-1], MAX_ID + 1]}),
        "id as text": _raw({**good, "k": [*keyset[:-1], "5"]}),
        "boolean id": _raw({**good, "k": [*keyset[:-1], True]}),
        "wrong hash": _raw({**good, "f": "0" * 16}),
        "over-long": "A" * (MAX_CURSOR_LENGTH + 1),
    }
    if name == TRANSACTIONS:
        cursors["date without dashes"] = _raw({**good, "k": ["20260310", 5]})
    return cursors


@pytest.mark.parametrize("name", list(LISTS))
async def test_a_malformed_or_mismatched_cursor_is_invalid_cursor(
    client: AsyncClient, name: str
) -> None:
    path = LISTS[name][0]

    for what, cursor in _tampered(name).items():
        response = await client.get(path, params={"cursor": cursor}, headers=AUTH)

        assert (response.status_code, error_of(response).code) == (422, "invalid_cursor"), what
        assert details_of(response)[0]["loc"] == ["query", "cursor"], what


async def test_a_cursor_from_other_filters_is_invalid_for_each_changed_filter(
    client: AsyncClient,
) -> None:
    changes: dict[str, list[dict[str, Any]]] = {
        "/transactions": [
            {"account_id": 1},
            {"date_from": "2026-01-01"},
            {"date_to": "2026-12-31"},
            {"category_id": 1},
            {"uncategorized": "true"},
            {"period": "2026-03"},
        ],
        "/import-jobs": [{"status": "failed"}, {"account_id": 1}],
        "/transfer-matches": [{"transaction_id": 1}, {"account_id": 1}],
    }
    for name, (path, keyset, filters) in LISTS.items():
        cursor = encode_cursor(name, tuple(keyset), filters)
        same = await client.get(path, params={"cursor": cursor}, headers=AUTH)
        assert same.status_code == 200, name
        for change in changes[path]:
            response = await client.get(path, params={"cursor": cursor, **change}, headers=AUTH)
            assert (response.status_code, error_of(response).code) == (422, "invalid_cursor"), (
                change
            )


async def test_the_limit_is_not_part_of_the_filter_hash(client: AsyncClient) -> None:
    path, keyset, filters = LISTS[TRANSACTIONS]
    cursor = encode_cursor(TRANSACTIONS, tuple(keyset), filters)

    response = await client.get(path, params={"cursor": cursor, "limit": 7}, headers=AUTH)

    assert response.status_code == 200


async def test_an_inverted_date_range_is_a_422_with_a_loc(client: AsyncClient) -> None:
    response = await client.get(
        "/transactions", params={"date_from": "2026-03-31", "date_to": "2026-03-01"}, headers=AUTH
    )

    assert (response.status_code, error_of(response).code) == (422, "invalid_request")
    assert details_of(response)[0]["loc"] == ["query", "date_from"]


async def test_the_cursor_is_decoded_before_the_date_range_is_checked(
    client: AsyncClient,
) -> None:
    response = await client.get(
        "/transactions",
        params={"cursor": "garbage", "date_from": "2026-03-31", "date_to": "2026-03-01"},
        headers=AUTH,
    )

    assert error_of(response).code == "invalid_cursor"
