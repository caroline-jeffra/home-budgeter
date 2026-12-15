"""Upload, run the job, read it back: the old import answer from the queued import."""

import io
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.errors import (
    BalanceConflictDetails,
    ErrorBody,
    ErrorCode,
    ErrorResponse,
    generic_code,
)
from app.importer import import_csv
from app.runner import Importer, run_next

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
    importer: Importer = import_csv,
) -> Response:
    """Uploads a file and, when it is queued, runs that job by id and reads it back.

    Answers the upload gave from stored data (200, 400, 404, 409, 413, 422) come back as
    they are. A queued upload must answer 202 with a `Location`; the job is run once, and
    what comes back is the result with status 200, or the job's error with its stored
    status in the error envelope."""
    response = await client.post(f"/accounts/{account_id}/import", files=files, headers=AUTH)
    if response.status_code != 202:
        return response
    job = response.json()
    assert response.headers["Location"] == f"/import-jobs/{job['id']}"
    assert job["status"] == "queued"
    await run_next(session, job["id"], importer=importer)
    read = await client.get(response.headers["Location"], headers=AUTH)
    job = read.json()
    if job["result"] is not None:
        return Response(200, json=job["result"])
    assert job["error"] is not None, job
    return Response(job["error"]["status"], json=_envelope(job["error"]))


def _envelope(error: dict[str, Any]) -> dict[str, Any]:
    """A stored job error as the synchronous endpoint's error body."""
    status, detail = error["status"], error["detail"]
    if isinstance(detail, str):
        return ErrorResponse(
            error=ErrorBody(code=generic_code(status), message=detail, details=None)
        ).model_dump(mode="json")
    return ErrorResponse(
        error=ErrorBody(
            code=ErrorCode.BALANCE_CONFLICT,
            message=detail["message"],
            details=BalanceConflictDetails(conflicts=detail["conflicts"]),
        )
    ).model_dump(mode="json")
