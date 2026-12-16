"""Tests for the /health endpoint."""

from httpx import AsyncClient


async def test_health_returns_ok(root_client: AsyncClient) -> None:
    """Test that the /health endpoint returns ok."""
    result = await root_client.get("/health")

    assert result.json() == {"status": "ok"}
