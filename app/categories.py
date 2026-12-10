"""Shared category lookups: reading a category before something new points at it."""

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Category


async def read_for_use(session: AsyncSession, category_id: int) -> Category | None:
    """The category read fresh under a `FOR SHARE` lock, or None when there is none.

    The lock makes a concurrent deactivation, which takes `FOR UPDATE`, wait for this
    request, so a category cannot be deactivated between this check and the commit. Each
    caller keeps its own answer for an unknown category."""
    category: Category | None = await session.scalar(
        select(Category)
        .where(Category.id == category_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    return category


def require_active(category: Category) -> None:
    """Refuse a deactivated category with a 409 naming it."""
    if category.archived_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Category {category.name} is deactivated",
        )
