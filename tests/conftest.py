"""Shared pytest fixtures for the test suite."""

import asyncio
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass

import pytest
from alembic.config import Config
from httpx import ASGITransport, AsyncClient, Response
from psycopg.pq import TransactionStatus
from pytest_asyncio import fixture
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from alembic import command
from app.db import engine, get_session
from app.main import app
from tests.real_commits import RealDb


def _declared_statuses(method: str, path: str) -> set[int] | None:
    """The statuses the OpenAPI document declares for a request, None when no route matches.

    The document is the one clients are generated from. A literal path wins over a templated
    one. A route that takes input and declares no 422 would add FastAPI's own
    `HTTPValidationError` to the document, which `test_openapi.py` forbids, so a 422 is only
    ever declared by `errors(...)`."""
    best: tuple[int, set[int]] | None = None
    for template, item in app.openapi()["paths"].items():
        operation = item.get(method.lower())
        if operation is None:
            continue
        pattern = re.sub(r"\{[^}]+\}", "[^/]+", template)
        if re.fullmatch(pattern, path):
            weight = template.count("{")
            if best is None or weight < best[0]:
                declared = {int(code) for code in operation["responses"] if code.isdigit()}
                best = (weight, declared)
    return None if best is None else best[1]


async def require_declared_status(response: Response) -> None:
    """Fails any test whose 4xx or 5xx answer is not declared for the route that gave it.

    The route is found again from the request's method and path. Exempt are a path no route
    matches, which is the routing 404 or 405, and 500, which no route declares. It checks every
    status the suite exercises; it cannot prove the statuses no test hits."""
    status = response.status_code
    if status < 400 or status == 500:
        return
    request = response.request
    declared = _declared_statuses(request.method, request.url.path)
    if declared is not None:
        assert status in declared, (
            f"{request.method} {request.url.path} answered {status} but declares "
            f"{sorted(declared)}: add it to the route's `errors(...)`"
        )


@dataclass
class Clients:
    """The API client, whose base URL ends in `/v1`, and a root client for `/health` and for
    following a `Location`, which is a path from the API origin."""

    api: AsyncClient
    root: AsyncClient


@fixture
async def clients(session: AsyncSession) -> AsyncGenerator[Clients]:
    """Yields both clients, sharing the test's session through one `get_session` override."""
    app.dependency_overrides[get_session] = lambda: session
    transport = ASGITransport(app=app)
    try:
        async with (
            AsyncClient(
                transport=transport,
                base_url="http://test/v1",
                event_hooks={"response": [require_declared_status]},
            ) as api,
            AsyncClient(transport=transport, base_url="http://test") as root,
        ):
            yield Clients(api=api, root=root)
    finally:
        app.dependency_overrides.clear()


@fixture
async def client(clients: Clients) -> AsyncClient:
    """The API client: paths are relative to `/v1`."""
    return clients.api


@fixture
async def root_client(clients: Clients) -> AsyncClient:
    """A client at the API origin, for `/health` and for following `Location` headers."""
    return clients.root


@fixture(scope="session")
async def _schema() -> AsyncGenerator[None]:
    """Build the test schema by running the migrations, then tear it down.

    Schema comes from Alembic to ensure build mirrors production."""
    if not (engine.url.database or "").endswith("_test"):
        pytest.exit(
            f"refusing to run: {engine.url.database!r} is not a *_test database", returncode=1
        )
    config = Config("alembic.ini")
    await asyncio.to_thread(command.upgrade, config, "head")
    yield
    await asyncio.to_thread(command.downgrade, config, "base")


@fixture
async def connection(_schema: None) -> AsyncGenerator[AsyncConnection]:
    """Yields a connection inside a transaction that is rolled back after each test."""
    conn: AsyncConnection = await engine.connect()
    transaction = await conn.begin()
    try:
        yield conn
    finally:
        await transaction.rollback()
        await conn.close()


@fixture
async def session(connection: AsyncConnection) -> AsyncGenerator[AsyncSession]:
    """Yields a session whose writes are rolled back after each test.

    Every test starts from the same schema-only database."""
    db_session = AsyncSession(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    try:
        yield db_session
    finally:
        await db_session.close()


@fixture(autouse=True)
async def _splits_add_up(
    session: AsyncSession, connection: AsyncConnection
) -> AsyncGenerator[None]:
    """Fails a test that left a transaction's splits wrong.

    The test session never really commits, so the deferred triggers that guard the splits
    never fire. Making them immediate before the rollback runs them on what the test wrote.
    A test that deliberately breaks the rule commits for real, with `real`."""
    yield
    raw = await connection.get_raw_connection()
    if raw.driver_connection.info.transaction_status == TransactionStatus.INERROR:  # type: ignore[union-attr]
        # A test that provoked a database error has nothing left to check: the whole
        # transaction is lost, and with it every row the test wrote.
        return
    await connection.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


@fixture(autouse=True)
async def _no_leftover_jobs(_schema: None) -> None:
    """Fails loudly when an earlier test left a committed import job behind."""
    async with engine.connect() as connection:
        left = (await connection.execute(text("SELECT id FROM import_jobs ORDER BY id"))).all()
    if left:
        pytest.fail(
            f"a previous test left committed import jobs {[row.id for row in left]}; "
            "a real-commit test must use the `real` fixture so its rows are removed",
            pytrace=False,
        )


@fixture
async def real(_schema: None) -> AsyncGenerator[RealDb]:
    """Yields a helper for tests that really commit on separate connections.

    Its finalizer stops tasks and processes the test tracked and deletes every committed
    row, even when the test fails."""
    helper = RealDb()
    try:
        yield helper
    finally:
        await helper.cleanup()
