"""Tests for category rules: matching, precedence, applying and the endpoints."""

import io
from datetime import datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.ingest import NORMALIZER_VERSION
from app.models import CategorizedBy, CategoryRule, MatchType, Transaction
from app.rules import apply_rules, apply_rules_by_rule, best_rule, candidates, matches, precedence
from app.void import void_batch
from tests.factories import (
    make_account,
    make_category,
    make_import_batch,
    make_rule,
    make_split,
    make_transaction,
)
from tests.test_ingest import TWO_ROWS

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


def _rule(
    rule_id: int, token: str, match_type: MatchType = MatchType.CONTAINS, times_applied: int = 0
) -> CategoryRule:
    """An unsaved rule, for the pure matching functions."""
    return CategoryRule(
        id=rule_id,
        category_id=rule_id,
        match_token=token,
        match_type=match_type,
        times_applied=times_applied,
    )


@pytest.mark.parametrize(
    ("match_type", "token", "description", "expected"),
    [
        (MatchType.EXACT, "albert heijn", "albert heijn", True),
        (MatchType.EXACT, "albert heijn", "albert heijn to go", False),
        (MatchType.CONTAINS, "albert heijn", "google pay albert heijn amsterdam", True),
        (MatchType.CONTAINS, "albert heijn", "albertheijn", False),
        (MatchType.CONTAINS, "heijn", "", False),
    ],
)
def test_matches(match_type: MatchType, token: str, description: str, expected: bool) -> None:
    assert matches(_rule(1, token, match_type), description) is expected


def test_precedence_is_exact_then_longest_then_most_applied_then_oldest() -> None:
    often = _rule(1, "heijn", times_applied=9)
    longer = _rule(2, "albert heijn")
    exact = _rule(3, "ah", MatchType.EXACT)
    same_length_often = _rule(4, "jumbo", times_applied=9)
    older = _rule(5, "plus")
    newer = _rule(6, "lidl")

    ordered = sorted([newer, older, same_length_often, often, longer, exact], key=precedence)

    assert [rule.id for rule in ordered] == [3, 2, 1, 4, 5, 6]


def test_best_rule_takes_the_first_match_in_precedence_order() -> None:
    ordered = sorted([_rule(1, "heijn", times_applied=9), _rule(2, "albert heijn")], key=precedence)

    assert best_rule(ordered, "pay albert heijn").id == 2  # type: ignore[union-attr]
    assert best_rule(ordered, "pay jan heijn").id == 1  # type: ignore[union-attr]
    assert best_rule(ordered, "pay jumbo") is None


async def test_apply_categorizes_matching_uncategorized_rows(session: AsyncSession) -> None:
    rule = await make_rule(session, match_token="albert heijn")
    hit = await make_transaction(session, description="google pay albert heijn")
    miss = await make_transaction(session, description="google pay jumbo")

    categorized = await apply_rules(session)

    assert categorized == 1
    assert (hit.category_id, hit.categorized_by) == (rule.category_id, CategorizedBy.RULE)
    assert (miss.category_id, miss.categorized_by) == (None, None)
    assert rule.times_applied == 1


async def test_apply_reports_each_rules_own_count_and_stores_times_applied(
    session: AsyncSession,
) -> None:
    heijn = await make_rule(session, match_token="albert heijn")
    jumbo = await make_rule(session, match_token="jumbo", times_applied=5)
    for description in ("albert heijn a", "albert heijn b", "jumbo c", "other"):
        await make_transaction(session, description=description)

    counts = await apply_rules_by_rule(session)

    assert counts == {heijn.id: 2, jumbo.id: 1}
    rows = await session.execute(
        select(CategoryRule.id, CategoryRule.times_applied).execution_options(
            populate_existing=True
        )
    )
    stored = {rule_id: times for rule_id, times in rows}
    assert stored == {heijn.id: 2, jumbo.id: 6}
    assert (heijn.times_applied, jumbo.times_applied) == (2, 6)


async def test_apply_never_overrides_an_existing_category(session: AsyncSession) -> None:
    mine = await make_category(session)
    await make_rule(session, match_token="albert heijn")
    row = await make_transaction(
        session,
        description="albert heijn",
        category_id=mine.id,
        categorized_by=CategorizedBy.MANUAL,
    )

    assert await apply_rules(session) == 0
    assert (row.category_id, row.categorized_by) == (mine.id, CategorizedBy.MANUAL)


async def test_apply_uses_the_strongest_rule(session: AsyncSession) -> None:
    await make_rule(session, match_token="heijn", times_applied=50)
    strongest = await make_rule(session, match_token="albert heijn", match_type=MatchType.EXACT)
    row = await make_transaction(session, description="albert heijn")

    await apply_rules(session)

    assert row.category_id == strongest.category_id


async def test_apply_moves_the_full_amount_split_and_skips_split_rows(
    session: AsyncSession,
) -> None:
    rule = await make_rule(session, match_token="albert heijn")
    whole = await make_transaction(session, description="albert heijn")
    whole_split = await make_split(session, whole)
    divided = await make_transaction(session, description="albert heijn", amount_cents=-1_000)
    await make_split(session, divided, amount_cents=-400)
    await make_split(session, divided, amount_cents=-600)

    assert await apply_rules(session) == 1

    await session.refresh(whole_split)
    assert whole_split.category_id == rule.category_id
    assert divided.category_id is None


async def test_apply_can_be_limited_to_one_import(session: AsyncSession) -> None:
    await make_rule(session, match_token="albert heijn")
    account = await make_account(session)
    batch = await make_import_batch(session, account)
    in_batch = await make_transaction(
        session, account, description="albert heijn", import_batch_id=batch.id
    )
    outside = await make_transaction(session, account, description="albert heijn")

    assert await apply_rules(session, import_batch_id=batch.id) == 1
    assert (in_batch.category_id is None, outside.category_id is None) == (False, True)


async def test_the_sql_prefilter_agrees_with_the_matcher(session: AsyncSession) -> None:
    """Every row the matcher accepts is fetched, wildcards in a token included."""
    rules = [
        await make_rule(session, match_token="albert heijn", match_type=MatchType.EXACT),
        await make_rule(session, match_token="50% off"),
        await make_rule(session, match_token="a_b"),
    ]
    descriptions = [
        "albert heijn",
        "albert heijn to go",
        "sale 50% off today",
        "sale 500 off today",
        "shop a_b west",
        "shop axb west",
        "",
    ]
    for description in descriptions:
        await make_transaction(session, description=description)

    fetched = (
        await session.scalars(select(Transaction.description).where(candidates(rules)))
    ).all()

    expected = [d for d in descriptions if any(matches(rule, d) for rule in rules)]
    assert (
        sorted(fetched)
        == sorted(expected)
        == ["albert heijn", "sale 50% off today", "shop a_b west"]
    )


async def test_voiding_a_batch_keeps_rules_confirmed_against_its_rows(
    session: AsyncSession,
) -> None:
    account = await make_account(session)
    batch = await make_import_batch(session, account)
    row = await make_transaction(session, account, import_batch_id=batch.id)
    rule = await make_rule(session, match_token="albert heijn", source_transaction_id=row.id)

    await void_batch(session, batch.id, "wrong file")

    await session.refresh(rule)
    assert (rule.match_token, rule.source_transaction_id) == ("albert heijn", None)


async def test_rule_create_normalizes_the_token_then_lists(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)

    created = await client.post(
        "/category-rules",
        json={"category_id": category.id, "match_token": "ALBERT HEIJN 1234"},
        headers=AUTH,
    )

    assert created.status_code == 201
    assert (created.json()["match_token"], created.json()["match_type"]) == (
        "albert heijn",
        "contains",
    )
    listed = await client.get("/category-rules", headers=AUTH)
    assert [rule["match_token"] for rule in listed.json()] == ["albert heijn"]


async def test_a_rule_created_through_the_endpoint_carries_the_current_normalizer_version(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)

    created = await client.post(
        "/category-rules",
        json={"category_id": category.id, "match_token": "albert heijn"},
        headers=AUTH,
    )

    rule = await session.get(CategoryRule, created.json()["id"], populate_existing=True)
    assert rule is not None
    assert rule.normalizer_version == NORMALIZER_VERSION


async def test_the_database_refuses_an_empty_match_token(session: AsyncSession) -> None:
    with pytest.raises(IntegrityError, match="match_token_not_empty"):
        await make_rule(session, match_token="")


async def test_rules_list_strongest_first(client: AsyncClient, session: AsyncSession) -> None:
    await make_rule(session, match_token="heijn")
    await make_rule(session, match_token="albert heijn")
    await make_rule(session, match_token="ah", match_type=MatchType.EXACT)

    listed = await client.get("/category-rules", headers=AUTH)

    assert [rule["match_token"] for rule in listed.json()] == ["ah", "albert heijn", "heijn"]


async def test_duplicate_rule_is_409_but_another_match_type_is_fine(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    body = {"category_id": category.id, "match_token": "albert heijn"}
    await client.post("/category-rules", json=body, headers=AUTH)

    again = await client.post("/category-rules", json=body, headers=AUTH)
    exact = await client.post("/category-rules", json={**body, "match_type": "exact"}, headers=AUTH)

    assert (again.status_code, exact.status_code) == (409, 201)


async def test_rule_with_nothing_left_after_normalizing_is_422(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)

    response = await client.post(
        "/category-rules",
        json={"category_id": category.id, "match_token": "SEPA 123456"},
        headers=AUTH,
    )

    assert response.status_code == 422


async def test_rule_for_an_unknown_category_is_404(client: AsyncClient) -> None:
    response = await client.post(
        "/category-rules", json={"category_id": 999_999, "match_token": "jumbo"}, headers=AUTH
    )

    assert response.status_code == 404


async def test_deleting_a_rule_keeps_the_categories_it_gave(
    client: AsyncClient, session: AsyncSession
) -> None:
    rule = await make_rule(session, match_token="albert heijn")
    row = await make_transaction(session, description="albert heijn")
    await apply_rules(session)

    deleted = await client.delete(f"/category-rules/{rule.id}", headers=AUTH)

    assert deleted.status_code == 204
    assert (await client.delete(f"/category-rules/{rule.id}", headers=AUTH)).status_code == 404
    await session.refresh(row)
    assert row.category_id == rule.category_id


async def test_apply_endpoint_reports_how_many_rows_it_categorized(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_rule(session, match_token="albert heijn")
    await make_transaction(session, description="albert heijn")
    await make_transaction(session, description="pay albert heijn")
    await make_transaction(session, description="jumbo")

    first = await client.post("/category-rules/apply", headers=AUTH)
    second = await client.post("/category-rules/apply", headers=AUTH)

    assert (first.json(), second.json()) == ({"categorized": 2}, {"categorized": 0})


async def test_rule_endpoints_require_auth(client: AsyncClient) -> None:
    assert (await client.get("/category-rules")).status_code == 401
    assert (await client.post("/category-rules", json={})).status_code == 401
    assert (await client.post("/category-rules/apply")).status_code == 401
    assert (await client.delete("/category-rules/1")).status_code == 401


async def test_an_import_runs_the_rules_over_its_new_rows(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    rule = await make_rule(session, match_token="kiosk")
    earlier = await make_transaction(session, account, description="kiosk")

    response = await client.post(
        f"/accounts/{account.id}/import",
        files={"file": ("export.csv", io.BytesIO("\r\n".join(TWO_ROWS).encode()), "text/csv")},
        headers=AUTH,
    )

    assert response.status_code == 200
    assert response.json()["categorized"] == 1
    imported = (
        await session.scalars(
            select(Transaction).where(Transaction.import_batch_id == response.json()["batch_id"])
        )
    ).all()
    assert sorted(row.category_id or 0 for row in imported) == [0, rule.category_id]
    await session.refresh(earlier)
    assert earlier.category_id is None


async def test_an_import_leaves_a_row_uncategorized_when_only_a_dormant_rule_matches(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    retired = await make_category(session, archived_at=datetime(2026, 5, 1))
    await make_rule(session, retired, match_token="kiosk")

    response = await client.post(
        f"/accounts/{account.id}/import",
        files={"file": ("export.csv", io.BytesIO("\r\n".join(TWO_ROWS).encode()), "text/csv")},
        headers=AUTH,
    )

    assert response.json()["categorized"] == 0


async def test_apply_skips_a_dormant_rule_and_leaves_its_times_applied(
    client: AsyncClient, session: AsyncSession
) -> None:
    retired = await make_category(session, archived_at=datetime(2026, 5, 1))
    rule = await make_rule(session, retired, match_token="albert heijn", times_applied=7)
    row = await make_transaction(session, description="albert heijn")

    response = await client.post("/category-rules/apply", headers=AUTH)

    assert response.json() == {"categorized": 0}
    await session.refresh(row)
    await session.refresh(rule)
    assert (row.category_id, rule.times_applied) == (None, 7)


async def test_a_weaker_active_rule_takes_a_row_a_stronger_dormant_rule_matches(
    client: AsyncClient, session: AsyncSession
) -> None:
    retired = await make_category(session, archived_at=datetime(2026, 5, 1))
    active = await make_category(session)
    await make_rule(session, retired, match_token="albert heijn")
    await make_rule(session, active, match_token="heijn")
    row = await make_transaction(session, description="albert heijn")

    await client.post("/category-rules/apply", headers=AUTH)

    await session.refresh(row)
    assert row.category_id == active.id


async def test_the_list_flags_a_dormant_rule_and_the_create_response_is_active(
    client: AsyncClient, session: AsyncSession
) -> None:
    retired = await make_category(session, archived_at=datetime(2026, 5, 1))
    live = await make_category(session)
    dormant = await make_rule(session, retired, match_token="old shop")

    created = await client.post(
        "/category-rules", json={"category_id": live.id, "match_token": "new shop"}, headers=AUTH
    )
    listed = await client.get("/category-rules", headers=AUTH)

    assert created.json()["active"] is True
    assert {rule["id"]: rule["active"] for rule in listed.json()} == {
        dormant.id: False,
        created.json()["id"]: True,
    }


async def test_a_rule_categorizes_again_after_its_category_is_reactivated(
    client: AsyncClient, session: AsyncSession
) -> None:
    retired = await make_category(session, archived_at=datetime(2026, 5, 1))
    category_id = retired.id
    await make_rule(session, retired, match_token="albert heijn")
    row = await make_transaction(session, description="albert heijn")
    await client.post("/category-rules/apply", headers=AUTH)

    await client.patch(f"/categories/{category_id}", json={"archived": False}, headers=AUTH)
    applied = await client.post("/category-rules/apply", headers=AUTH)

    assert applied.json() == {"categorized": 1}
    await session.refresh(row)
    assert row.category_id == category_id
