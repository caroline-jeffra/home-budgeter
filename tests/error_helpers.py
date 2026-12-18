"""Reading the one error body every non-2xx response carries."""

from typing import Any, NamedTuple

from httpx import Response


class ErrorOf(NamedTuple):
    """The code and message of an error response."""

    code: str
    message: str


def error_of(response: Response) -> ErrorOf:
    """The code and message of an error response, failing if the body is not the envelope."""
    body: dict[str, Any] = response.json()
    assert set(body) == {"error"}, body
    error = body["error"]
    assert set(error) == {"code", "message", "details"}, error
    return ErrorOf(error["code"], error["message"])


def details_of(response: Response) -> Any:
    """The `details` of an error response."""
    return response.json()["error"]["details"]
