"""Upload, run the job, read it back: the old import answer from the queued import."""

import io
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.runner import Importer, run_next
from app.statement_import import import_upload

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


def bytes_upload(body: bytes, name: str = "export.csv") -> dict[str, tuple[str, io.BytesIO, str]]:
    """Builds a multipart file payload from raw bytes."""
    return {"file": (name, io.BytesIO(body), "text/csv")}


def csv_upload(
    lines: list[str], name: str = "export.csv"
) -> dict[str, tuple[str, io.BytesIO, str]]:
    """Builds a multipart file payload from CSV lines."""
    return bytes_upload("\r\n".join(lines).encode("utf-8"), name)


async def upload_and_run(
    client: AsyncClient,
    session: AsyncSession,
    account_id: int,
    files: dict[str, Any],
    *,
    importer: Importer = import_upload,
) -> Response:
    """Uploads a file and, when it is queued, runs that job by id and reads it back.

    Answers the upload gave from stored data (200, 400, 404, 409, 413, 422) come back as
    they are. A queued upload must answer 202 with a `Location`; the job is run once, and
    what comes back is the result with status 200, or the job's error with its stored
    status in the error envelope."""
    response = await client.post(f"/accounts/{account_id}/imports", files=files, headers=AUTH)
    if response.status_code != 202:
        return response
    job = response.json()
    location = response.headers["Location"]
    assert location == f"/v1/import-jobs/{job['id']}"
    assert job["status"] == "queued"
    await run_next(session, job["id"], importer=importer)
    # The client sits at `/v1`, so the path is followed without that prefix; the tests of the
    # `Location` header itself follow the full value with the root client.
    read = await client.get(location.removeprefix("/v1"), headers=AUTH)
    job = read.json()
    if job["result"] is not None:
        return Response(200, json=job["result"])
    assert job["error"] is not None, job
    error = job["error"]
    return Response(
        error["status"],
        json={"error": {k: error[k] for k in ("code", "message", "details")}},
    )
