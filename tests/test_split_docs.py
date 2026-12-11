"""Tests that the split and transfer match routes are documented in /docs."""

from httpx import AsyncClient

SPLITS = "/transactions/{transaction_id}/splits"
SPLIT = "/transactions/{transaction_id}/splits/{split_id}"


async def test_each_new_route_has_a_response_model_and_its_error_responses(
    client: AsyncClient,
) -> None:
    spec = (await client.get("/openapi.json")).json()
    routes = [
        (SPLITS, "get", "200", {"404"}),
        (SPLITS, "post", "201", {"404", "409", "422"}),
        (SPLIT, "patch", "200", {"404", "409", "422"}),
        (SPLIT, "delete", "200", {"404", "409", "422"}),
        ("/transactions", "post", "201", {"400", "409", "422"}),
        ("/transfer-matches", "post", "201", {"404", "409", "422"}),
        ("/transfer-matches", "get", "200", set()),
        ("/transfer-matches/{match_id}", "delete", "204", {"404"}),
    ]

    for path, method, success, errors in routes:
        responses = spec["paths"][path][method]["responses"]
        assert success in responses, (path, method)
        assert errors <= responses.keys(), (path, method)
        if success != "204":
            assert "schema" in responses[success]["content"]["application/json"], (path, method)
