"""The deployment files: the Compose worker service and the deploy job's worker check."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent


def compose_services() -> dict[str, Any]:
    """The services `docker compose config` resolves, with throwaway secrets in the environment."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", ""),
        "POSTGRES_PASSWORD": "not-a-secret",
        "API_TOKEN": "not-a-token",
    }
    result = subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "config", "--format", "json"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    services: dict[str, Any] = json.loads(result.stdout)["services"]
    return services


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not installed")
def test_the_worker_service_shares_the_apis_image_and_environment() -> None:
    services = compose_services()
    api, worker = services["api"], services["worker"]

    assert worker["image"] == api["image"]
    assert worker["environment"] == api["environment"]
    assert worker["restart"] == api["restart"]
    assert worker["command"] == ["python", "-m", "app.worker"]
    assert worker["stop_grace_period"] == "1m0s"
    assert worker["depends_on"]["db"]["condition"] == "service_healthy"


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not installed")
def test_the_api_keeps_the_images_default_command() -> None:
    assert compose_services()["api"].get("command") is None


def test_the_deploy_script_checks_the_worker_after_compose_up() -> None:
    workflow = (REPO / ".github" / "workflows" / "ci.yml").read_text()

    up = workflow.index("docker compose up -d")
    check = re.search(r"docker compose ps -q worker", workflow)

    assert check is not None
    assert check.start() > up
    assert "running 0" in workflow[check.start() :]
    assert "exit 1" in workflow[check.start() :]
