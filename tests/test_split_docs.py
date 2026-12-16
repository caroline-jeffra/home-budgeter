"""Tests that the split and transfer match routes are documented in /docs."""

from httpx import AsyncClient

SPLITS = "/v1/transactions/{transaction_id}/splits"
SPLIT = "/v1/transactions/{transaction_id}/splits/{split_id}"


async def test_each_new_route_has_a_response_model_and_its_error_responses(
    root_client: AsyncClient,
) -> None:
    spec = (await root_client.get("/openapi.json")).json()
    routes = [
        (SPLITS, "get", "200", {"404"}),
        (SPLITS, "post", "201", {"404", "409", "422"}),
        (SPLIT, "patch", "200", {"404", "409", "422"}),
        (SPLIT, "delete", "200", {"404", "409", "422"}),
        ("/v1/transactions", "post", "201", {"409", "422"}),
        ("/v1/transfer-matches", "post", "201", {"404", "409", "422"}),
        ("/v1/transfer-matches", "get", "200", set()),
        ("/v1/transfer-matches/{match_id}", "delete", "204", {"404"}),
    ]

    for path, method, success, errors in routes:
        responses = spec["paths"][path][method]["responses"]
        assert success in responses, (path, method)
        assert errors <= responses.keys(), (path, method)
        if success != "204":
            assert "schema" in responses[success]["content"]["application/json"], (path, method)
