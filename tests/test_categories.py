"""Tests relating to Categories endpoints."""

from datetime import datetime

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from tests.factories import make_category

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
