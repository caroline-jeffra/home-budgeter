"""Async database engine and session management."""

from collections.abc import AsyncGenerator

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings

CONNECTION_TIMEOUTS = (
    "-c lock_timeout=5s -c statement_timeout=30s -c idle_in_transaction_session_timeout=60s"
)
CONNECTION_OPTIONS = f"{CONNECTION_TIMEOUTS} -c timezone=UTC"
"""The app's session settings; `timezone=UTC` makes every offset it reads or sends UTC."""

# Lock wait cut short by `lock_timeout`, and a deadlock the database broke by picking a loser.
RETRYABLE_LOCK_ERRORS = frozenset({"55P03", "40P01"})
LOCK_CONFLICT_DETAIL = "Another request is changing this data; retry in a moment."
UNIQUE_VIOLATION = "23505"


def sqlstate(exc: DBAPIError) -> str | None:
    """The SQLSTATE the database answered with, None when the driver gave none."""
    return getattr(exc.orig, "sqlstate", None)


engine = create_async_engine(
    settings.database_url,
    connect_args={"options": CONNECTION_OPTIONS},
    pool_pre_ping=True,
    # A file's values travel as statement parameters; keep them out of every error's text.
    hide_parameters=True,
)

SessionLocal = async_sessionmaker[AsyncSession](engine, expire_on_commit=False)


async def get_session() -> AsyncGenerator[AsyncSession]:
    """Yield a database session, closing on request completion."""
    async with SessionLocal() as session:
        yield session
