"""The Caddyfile's `@api` matcher against the routes the app actually serves."""

import re
from pathlib import Path

from app.main import app

CADDYFILE = Path(__file__).resolve().parent.parent / "Caddyfile"


def api_patterns() -> list[str]:
    match = re.search(r"^\s*@api\s+path\s+(.+)$", CADDYFILE.read_text(), re.MULTILINE)
    assert match is not None, "the Caddyfile has no `@api path ...` matcher"
    return match.group(1).split()


def caddy_path_matches(pattern: str, path: str) -> bool:
    """Caddy's path matcher: a trailing `*` is a prefix match, anything else is exact."""
    if pattern.endswith("*"):
        return path.startswith(pattern[:-1])
    return path == pattern


def served_paths() -> set[str]:
    """Every path the app serves: the documented routes plus the docs pages FastAPI adds."""
    paths = {path for path in app.openapi()["paths"]}
    paths |= {route.path for route in app.routes if hasattr(route, "path")}
    return paths


def test_every_route_the_app_serves_is_proxied_to_the_api() -> None:
    patterns = api_patterns()
    uncovered = sorted(
        path
        for path in served_paths()
        if not any(caddy_path_matches(pattern, path) for pattern in patterns)
    )
    assert uncovered == [], f"routes the Caddyfile would serve the frontend for: {uncovered}"


def test_the_api_matcher_does_not_claim_the_frontend() -> None:
    patterns = api_patterns()
    for path in ("/", "/index.html", "/assets/index.js", "/accounts"):
        assert not any(caddy_path_matches(pattern, path) for pattern in patterns), path
