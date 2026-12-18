"""Every non-2xx response has the one error body, whoever raised it."""

import logging
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Annotated, cast

import pytest
from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.exceptions import ResponseValidationError
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, field_validator
from sqlalchemy.exc import DataError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_session
from app.errors import ApiError, ErrorCode, ErrorResponse, ValidationIssue, generic_code
from app.main import app
from tests.error_helpers import details_of, error_of

AUTH = {"Authorization": f"Bearer {settings.api_token}"}
SECRET = "do-not-echo-this-value"

probes = APIRouter()


class Probe(BaseModel):
    """A body whose custom validator fails with a value in its message and context."""

    word: str

    @field_validator("word")
    @classmethod
    def _no_secrets(cls, value: str) -> str:
        if value == SECRET:
            raise ValueError(f"{value} is not allowed")
        return value


@probes.get("/_errors/api-error")
async def raises_api_error() -> None:
    raise ApiError(
        409,
        ErrorCode.CONFLICT,
        "nope",
        [ValidationIssue(loc=["body", "name"], msg="taken", type="value_error")],
        headers={"X-Probe": "yes"},
    )


@probes.get("/_errors/http-418")
async def raises_http_418() -> None:
    raise HTTPException(status_code=418, detail="teapot")


@probes.get("/_errors/http-599")
async def raises_http_599() -> None:
    raise HTTPException(status_code=599, detail="odd")


@probes.get("/_errors/http-404")
async def raises_http_404() -> None:
    raise HTTPException(status_code=404, detail="gone")


@probes.get("/_errors/runtime")
async def raises_runtime_error() -> None:
    raise RuntimeError(SECRET)


@probes.get("/_errors/operational")
async def raises_operational_error() -> None:
    raise OperationalError("SELECT 1", {}, cast(BaseException, SimpleNamespace(sqlstate="57014")))


@probes.get("/_errors/data")
async def raises_data_error() -> None:
    raise DataError(
        "INSERT INTO transactions",
        {"description": SECRET},
        cast(BaseException, SimpleNamespace(sqlstate="22001", args=(SECRET,))),
    )


class Counted(BaseModel):
    """A response model the probe below breaks."""

    count: int


@probes.get("/_errors/response", response_model=Counted)
async def returns_a_bad_response() -> dict[str, str]:
    return {"count": SECRET}


@probes.get("/_errors/lock")
async def raises_lock_error() -> None:
    raise OperationalError("SELECT 1", {}, cast(BaseException, SimpleNamespace(sqlstate="55P03")))


@probes.post("/_errors/validate")
async def validates(
    payload: Probe,
    n: Annotated[int, Query()],
    x_probe: Annotated[int, Header()],
) -> None:
    return None


app.include_router(
    probes,
    prefix="/v1",
    responses={
        code: {"model": ErrorResponse, "description": "a probe answer"}
        for code in (404, 409, 418, 422, 599)
    },
)


@pytest.fixture(autouse=True)
def _loggers_on() -> None:
    """The schema fixture runs Alembic, whose logging setup disables loggers made before it."""
    logging.getLogger("app.errors").disabled = False


@pytest.fixture
async def quiet_client(session: AsyncSession) -> AsyncGenerator[AsyncClient]:
    """A client that gets the 500 response instead of the exception the server would log."""
    app.dependency_overrides[get_session] = lambda: session
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with AsyncClient(transport=transport, base_url="http://test/v1") as ac:
            yield ac
    finally:
        app.dependency_overrides.clear()


def _is_envelope(response_json: dict[str, object]) -> None:
    ErrorResponse.model_validate(response_json)
    assert "detail" not in response_json


async def test_an_api_error_answers_its_own_fields_and_headers(client: AsyncClient) -> None:
    response = await client.get("/_errors/api-error", headers=AUTH)

    assert response.status_code == 409
    assert error_of(response) == ("conflict", "nope")
    assert details_of(response) == [
        {"loc": ["body", "name"], "msg": "taken", "type": "value_error"}
    ]
    assert response.headers["x-probe"] == "yes"
    _is_envelope(response.json())


async def test_an_http_exception_answers_the_generic_code_for_its_status(
    client: AsyncClient,
) -> None:
    gone = await client.get("/_errors/http-404", headers=AUTH)
    teapot = await client.get("/_errors/http-418", headers=AUTH)

    assert (gone.status_code, error_of(gone)) == (404, ("not_found", "gone"))
    assert details_of(gone) is None
    assert (teapot.status_code, error_of(teapot)) == (418, ("bad_request", "teapot"))


async def test_an_unlisted_server_status_falls_back_to_internal(client: AsyncClient) -> None:
    response = await client.get("/_errors/http-599", headers=AUTH)

    assert (response.status_code, error_of(response).code) == (599, "internal")
    assert generic_code(503) is ErrorCode.INTERNAL
    assert generic_code(429) is ErrorCode.BAD_REQUEST


async def test_an_unknown_path_is_route_not_found_and_a_missing_entity_is_not_found(
    client: AsyncClient,
) -> None:
    unknown = await client.get("/no-such-path", headers=AUTH)
    missing = await client.get("/import-jobs/999999", headers=AUTH)

    assert (unknown.status_code, error_of(unknown).code) == (404, "route_not_found")
    assert (missing.status_code, error_of(missing).code) == (404, "not_found")
    assert details_of(unknown) is None


async def test_an_unversioned_path_is_route_not_found(root_client: AsyncClient) -> None:
    for path in ("/accounts", "/transactions", "/import-jobs", "/accounts/1/import"):
        response = await root_client.get(path, headers=AUTH)

        assert (response.status_code, error_of(response).code) == (404, "route_not_found"), path
    old_upload = await root_client.post("/accounts/1/import", headers=AUTH)
    assert (old_upload.status_code, error_of(old_upload).code) == (404, "route_not_found")


async def test_a_405_keeps_its_allow_header(root_client: AsyncClient) -> None:
    response = await root_client.post("/health", headers=AUTH)

    assert (response.status_code, error_of(response).code) == (405, "method_not_allowed")
    assert "GET" in response.headers["allow"]
    _is_envelope(response.json())


async def test_a_401_keeps_its_challenge_header(client: AsyncClient) -> None:
    response = await client.get("/accounts")

    assert (response.status_code, error_of(response).code) == (401, "unauthorized")
    assert response.headers["www-authenticate"] == "Bearer"
    assert details_of(response) is None


async def test_validation_issues_carry_only_loc_msg_and_type(client: AsyncClient) -> None:
    response = await client.post(
        "/_errors/validate",
        json={"word": SECRET},
        params={"n": "x"},
        headers={**AUTH, "X-Probe": "y"},
    )

    assert (response.status_code, error_of(response).code) == (422, "invalid_request")
    issues = details_of(response)
    assert {tuple(issue["loc"]) for issue in issues} == {
        ("body", "word"),
        ("query", "n"),
        ("header", "x-probe"),
    }
    assert all(set(issue) == {"loc", "msg", "type"} for issue in issues)
    assert "input" not in response.text
    assert "ctx" not in response.text


async def test_a_lock_error_is_a_409_locked(client: AsyncClient) -> None:
    response = await client.get("/_errors/lock", headers=AUTH)

    assert (response.status_code, error_of(response).code) == (409, "locked")
    assert details_of(response) is None


async def test_a_runtime_error_is_a_logged_500_without_its_text(
    quiet_client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="app.errors"):
        response = await quiet_client.get("/_errors/runtime", headers=AUTH)

    assert (response.status_code, error_of(response).code) == (500, "internal")
    assert SECRET not in response.text
    assert details_of(response) is None
    assert any(record.exc_info for record in caplog.records)


async def test_a_non_lock_database_error_is_a_logged_500_without_its_text(
    quiet_client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="app.errors"):
        response = await quiet_client.get("/_errors/operational", headers=AUTH)

    assert (response.status_code, error_of(response).code) == (500, "internal")
    assert "SELECT" not in response.text
    assert "OperationalError" in caplog.text
    assert "57014" in caplog.text
    assert not any(record.exc_info for record in caplog.records)


async def test_a_database_error_is_logged_by_type_and_sqlstate_only(
    quiet_client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger="app.errors"):
        response = await quiet_client.get("/_errors/data", headers=AUTH)

    assert (response.status_code, error_of(response).code) == (500, "internal")
    assert "DataError" in caplog.text
    assert "22001" in caplog.text
    assert SECRET not in caplog.text
    assert not any(record.exc_info for record in caplog.records)


async def test_a_response_validation_error_is_logged_by_type_and_location_only(
    quiet_client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger="app.errors"):
        response = await quiet_client.get("/_errors/response", headers=AUTH)

    assert (response.status_code, error_of(response).code) == (500, "internal")
    assert ResponseValidationError.__name__ in caplog.text
    assert "response.count" in caplog.text
    assert SECRET not in caplog.text
    assert not any(record.exc_info for record in caplog.records)
