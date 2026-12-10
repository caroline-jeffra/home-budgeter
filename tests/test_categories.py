"""Tests relating to Categories endpoints."""

from datetime import datetime

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Category
from tests.factories import (
    make_budget_allocation,
    make_category,
    make_rule,
    make_split,
    make_transaction,
)

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def test_create_then_list_round_trip(client: AsyncClient) -> None:
    """A created category comes back from the list endpoint."""
    created = await client.post("/categories", json={"name": "Utilities"}, headers=AUTH)
    assert created.status_code == 201
    assert created.json()["is_recurring"] is False

    listed = await client.get("/categories", headers=AUTH)
    assert listed.status_code == 200
    assert [c["name"] for c in listed.json()] == ["Utilities"]


async def test_categories_require_auth(client: AsyncClient) -> None:
    """Both category endpoints sit on the authenticated router."""
    assert (await client.get("/categories")).status_code == 401
    assert (await client.post("/categories", json={"name": "Leaked"})).status_code == 401


async def test_duplicate_category_name_is_409(client: AsyncClient) -> None:
    """The unique constraint surfaces as a conflict, not a 500."""
    first = await client.post("/categories", json={"name": "Groceries"}, headers=AUTH)
    assert first.status_code == 201

    second = await client.post("/categories", json={"name": "Groceries"}, headers=AUTH)
    assert second.status_code == 409


async def test_a_new_category_reads_archived_at_null(client: AsyncClient) -> None:
    created = await client.post("/categories", json={"name": "Utilities"}, headers=AUTH)

    assert created.json()["archived_at"] is None


async def test_the_list_hides_a_deactivated_category_by_default(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_category(session, name="Active")
    await make_category(session, name="Retired", archived_at=datetime(2026, 5, 1, 9, 30))

    listed = await client.get("/categories", headers=AUTH)

    assert [c["name"] for c in listed.json()] == ["Active"]


async def test_include_archived_lists_every_category_with_its_timestamp(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_category(session, name="Active")
    await make_category(session, name="Retired", archived_at=datetime(2026, 5, 1, 9, 30))

    listed = await client.get("/categories?include_archived=true", headers=AUTH)

    assert [(c["name"], c["archived_at"]) for c in listed.json()] == [
        ("Active", None),
        ("Retired", "2026-05-01T09:30:00"),
    ]


async def _patch(client: AsyncClient, category_id: int, body: dict[str, object]) -> Response:
    return await client.patch(f"/categories/{category_id}", json=body, headers=AUTH)


async def test_patch_renames_a_category(client: AsyncClient, session: AsyncSession) -> None:
    category = await make_category(session, name="Grocries")

    response = await _patch(client, category.id, {"name": "Groceries"})

    assert response.status_code == 200
    assert response.json()["name"] == "Groceries"


async def test_patch_accepts_the_categorys_own_name(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session, name="Groceries")

    response = await _patch(client, category.id, {"name": "Groceries"})

    assert response.status_code == 200


async def test_patch_refuses_a_name_another_category_uses(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_category(session, name="Taken")
    other = await make_category(session, name="Other")

    response = await _patch(client, other.id, {"name": "Taken"})

    assert response.status_code == 409


async def test_patch_refuses_a_name_a_deactivated_category_holds(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_category(session, name="Retired", archived_at=datetime(2026, 5, 1))
    other = await make_category(session, name="Other")

    response = await _patch(client, other.id, {"name": "Retired"})

    assert response.status_code == 409


async def test_patch_changes_is_recurring(client: AsyncClient, session: AsyncSession) -> None:
    category = await make_category(session)

    response = await _patch(client, category.id, {"is_recurring": True})

    assert response.json()["is_recurring"] is True


async def test_patch_archives_then_reactivates(client: AsyncClient, session: AsyncSession) -> None:
    category = await make_category(session)

    archived = await _patch(client, category.id, {"archived": True})
    reactivated = await _patch(client, category.id, {"archived": False})

    assert archived.json()["archived_at"] is not None
    assert reactivated.json()["archived_at"] is None


async def test_archiving_again_keeps_the_original_timestamp(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session, archived_at=datetime(2026, 5, 1, 9, 30))

    response = await _patch(client, category.id, {"archived": True})

    assert response.json()["archived_at"] == "2026-05-01T09:30:00"


async def test_a_duplicate_name_leaves_the_category_active(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_category(session, name="Taken")
    category = await make_category(session, name="Other")

    response = await _patch(client, category.id, {"name": "Taken", "archived": True})

    assert response.status_code == 409
    await session.refresh(category)
    assert (category.name, category.archived_at) == ("Other", None)


async def test_a_deactivated_category_can_be_renamed(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session, archived_at=datetime(2026, 5, 1, 9, 30))

    response = await _patch(client, category.id, {"name": "Renamed"})

    assert (response.json()["name"], response.json()["archived_at"]) == (
        "Renamed",
        "2026-05-01T09:30:00",
    )


@pytest.mark.parametrize(
    "body", [{}, {"kind": "income"}, {"parent_id": 1}, {"name": "A", "kind": "income"}]
)
async def test_patch_rejects_an_empty_body_and_fields_it_cannot_change(
    client: AsyncClient, session: AsyncSession, body: dict[str, object]
) -> None:
    category = await make_category(session)

    response = await _patch(client, category.id, body)

    assert response.status_code == 422


async def test_patching_an_unknown_category_is_404(client: AsyncClient) -> None:
    response = await _patch(client, 999_999, {"name": "Ghost"})

    assert response.status_code == 404


async def test_patch_requires_auth(client: AsyncClient, session: AsyncSession) -> None:
    category = await make_category(session)

    response = await client.patch(f"/categories/{category.id}", json={"name": "Leaked"})

    assert response.status_code == 401


async def _delete(client: AsyncClient, category_id: int) -> Response:
    return await client.delete(f"/categories/{category_id}", headers=AUTH)


async def test_deleting_an_unused_category_removes_it(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    category_id = category.id

    response = await _delete(client, category_id)

    assert response.status_code == 204
    assert await session.get(Category, category_id) is None


async def test_deleting_a_deactivated_unused_category_removes_it(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session, archived_at=datetime(2026, 5, 1))
    category_id = category.id

    response = await _delete(client, category_id)

    assert response.status_code == 204
    assert await session.get(Category, category_id) is None


async def _referenced_by(session: AsyncSession, how: str) -> Category:
    """A category that exactly one kind of row points at."""
    category = await make_category(session)
    if how == "transaction":
        await make_transaction(session, category_id=category.id)
    elif how == "split":
        await make_split(session, category_id=category.id)
    elif how == "rule":
        await make_rule(session, category)
    elif how == "allocation":
        await make_budget_allocation(session, category=category)
    else:
        await make_category(session, parent_id=category.id)
    return category


@pytest.mark.parametrize("how", ["transaction", "split", "rule", "allocation", "child"])
async def test_deleting_a_category_in_use_deactivates_it(
    client: AsyncClient, session: AsyncSession, how: str
) -> None:
    category = await _referenced_by(session, how)
    category_id = category.id

    response = await _delete(client, category_id)

    assert response.status_code == 200
    assert response.json()["id"] == category_id
    assert response.json()["archived_at"] is not None
    assert await session.get(Category, category_id) is not None


async def test_deleting_a_deactivated_category_in_use_returns_it_unchanged(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session, archived_at=datetime(2026, 5, 1, 9, 30))
    await make_transaction(session, category_id=category.id)

    response = await _delete(client, category.id)

    assert response.status_code == 200
    assert response.json()["archived_at"] == "2026-05-01T09:30:00"


async def test_deactivating_by_delete_keeps_the_transactions_category(
    client: AsyncClient, session: AsyncSession
) -> None:
    category = await make_category(session)
    row = await make_transaction(session, category_id=category.id)

    await _delete(client, category.id)

    await session.refresh(row)
    assert row.category_id == category.id


async def test_deleting_an_unknown_category_is_404(client: AsyncClient) -> None:
    assert (await _delete(client, 999_999)).status_code == 404


async def test_delete_requires_auth(client: AsyncClient, session: AsyncSession) -> None:
    category = await make_category(session)

    assert (await client.delete(f"/categories/{category.id}")).status_code == 401


@pytest.mark.parametrize("name", ["", "x" * 201, "Food\x00"])
async def test_an_empty_oversized_or_nul_name_is_422_on_create_and_patch(
    client: AsyncClient, session: AsyncSession, name: str
) -> None:
    category = await make_category(session)

    created = await client.post("/categories", json={"name": name}, headers=AUTH)
    patched = await client.patch(f"/categories/{category.id}", json={"name": name}, headers=AUTH)

    assert (created.status_code, patched.status_code) == (422, 422)
