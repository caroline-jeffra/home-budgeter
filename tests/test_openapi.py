"""The OpenAPI document the frontend's types are generated from."""

import inspect
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter
from httpx import AsyncClient

from app import main
from app.errors import ErrorCode, conflict, errors
from app.main import app

HTTP_METHODS = {"get", "post", "put", "patch", "delete"}

undeclared = APIRouter()


@undeclared.get("/_openapi/undeclared-409")
async def raises_an_undeclared_status() -> dict[str, str]:
    raise conflict("not declared anywhere")


app.include_router(undeclared, prefix="/v1")


def _spec() -> dict[str, Any]:
    spec: dict[str, Any] = app.openapi()
    return spec


def _operations() -> list[tuple[str, str, dict[str, Any]]]:
    """Every operation of the API, leaving out the probe routes tests add to the app."""
    return [
        (path, method, operation)
        for path, item in _spec()["paths"].items()
        if "/_" not in path
        for method, operation in item.items()
        if method in HTTP_METHODS
    ]


def test_every_api_route_is_under_v1_except_health() -> None:
    paths = {path for path, _, _ in _operations()}

    assert "/health" in paths
    assert {path for path in paths if not path.startswith("/v1/")} == {"/health"}


def test_every_operation_has_a_tag_and_an_id_equal_to_its_function_name() -> None:
    operations = _operations()
    ids = [operation["operationId"] for _, _, operation in operations]

    assert len(ids) == len(set(ids))
    for path, method, operation in operations:
        assert operation.get("tags") or path == "/health", (method, path)
        function = getattr(main, operation["operationId"], None)
        assert inspect.iscoroutinefunction(function), (method, path, operation["operationId"])


def test_every_declared_error_references_error_response() -> None:
    for path, method, operation in _operations():
        for status, response in operation["responses"].items():
            if status.startswith(("4", "5")):
                schema = response["content"]["application/json"]["schema"]
                assert schema == {"$ref": "#/components/schemas/ErrorResponse"}, (
                    method,
                    path,
                    status,
                )


def test_fastapis_own_validation_error_schemas_are_gone() -> None:
    schemas = _spec()["components"]["schemas"]

    assert {"HTTPValidationError", "ValidationError"}.isdisjoint(schemas)


def test_every_api_operation_is_secured_with_the_bearer_scheme() -> None:
    spec = _spec()

    assert spec["components"]["securitySchemes"]["HTTPBearer"] == {
        "type": "http",
        "scheme": "bearer",
    }
    for path, method, operation in _operations():
        if path != "/health":
            assert operation["security"] == [{"HTTPBearer": []}], (method, path)
            assert "401" in operation["responses"], (method, path)


def test_details_and_next_cursor_are_required() -> None:
    schemas = _spec()["components"]["schemas"]

    assert set(schemas["ErrorBody"]["required"]) == {"code", "message", "details"}
    assert schemas["ErrorResponse"]["required"] == ["error"]
    for page in ("TransactionPage", "ImportJobPage", "TransferMatchPage"):
        assert set(schemas[page]["required"]) == {"items", "next_cursor"}, page


def test_the_error_codes_are_an_enum_and_the_description_maps_codes_to_details() -> None:
    schemas = _spec()["components"]["schemas"]

    assert set(schemas["ErrorCode"]["enum"]) == {code.value for code in ErrorCode}
    description = schemas["ErrorBody"]["description"]
    for code in ("invalid_request", "invalid_cursor", "already_exists", "unknown_reference"):
        assert f"`{code}`" in description
    for code in ErrorCode:
        assert f"`{code.value}`" in description
    assert "BalanceConflictDetails" in description and "AllocationImbalanceDetails" in description
    assert "append-only" in _spec()["info"]["description"]
    assert "`/v2`" in _spec()["info"]["description"]


def test_every_list_documents_its_cursor() -> None:
    for path in ("/v1/transactions", "/v1/import-jobs", "/v1/transfer-matches"):
        parameters = _spec()["paths"][path]["get"]["parameters"]
        (cursor,) = [p for p in parameters if p["name"] == "cursor"]
        assert "opaque" in cursor["description"]
        assert "missed or repeated" in cursor["description"]


def test_errors_declares_422_only_for_input_and_the_lock_409_for_writes() -> None:
    assert set(errors(404, 422)) == {404, 422}
    assert set(errors(404, 422, takes_input=False)) == {404}
    assert set(errors(write=True)) == {409}
    assert "locked" in errors(write=True)[409]["description"]


async def test_the_declared_status_hook_fails_a_status_no_route_declares(
    client: AsyncClient,
) -> None:
    with pytest.raises(AssertionError, match="declares"):
        await client.get("/_openapi/undeclared-409")


def test_already_exists_details_are_documented_as_a_list_or_null() -> None:
    sentence = "a `ValidationIssue` list when one field is to blame, otherwise null"
    assert (
        f"`already_exists` carries {sentence}"
        in _spec()["components"]["schemas"]["ErrorBody"]["description"]
    )
    readme = Path("README.md").read_text()
    assert f"`already_exists` carries {sentence}" in readme
