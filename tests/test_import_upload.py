"""Tests for the upload: it queues the import, answers 202 and keeps the synchronous answers."""

import asyncio
import hashlib
from functools import partial
from unittest.mock import ANY

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import main
from app.importer import import_csv
from app.jobs import claim_job
from app.jobs import enqueue_import as real_enqueue
from app.main import app
from app.models import BankName, ImportBatch, ImportJob, ImportJobStatus
from app.runner import RunOutcome, run_next
from app.void import void_batch
from app.worker import Worker
from tests.error_helpers import error_of
from tests.factories import make_account, make_import_batch
from tests.import_helpers import AUTH, bytes_upload, csv_upload, upload_and_run
from tests.real_commits import RealDb
from tests.test_ingest import BEA_LINE, HEADER, TRTP_LINE, TWO_ROWS
from tests.test_runner import csv_bytes, raising
from tests.test_worker import start, succeeded, until


async def post(client: AsyncClient, account_id: int, lines: list[str] = TWO_ROWS) -> Response:
    """Uploads CSV lines without running anything."""
    return await client.post(
        f"/accounts/{account_id}/imports", files=csv_upload(lines), headers=AUTH
    )


async def job_count(session: AsyncSession) -> int:
    """How many import jobs exist."""
    count = await session.scalar(select(func.count()).select_from(ImportJob))
    assert count is not None
    return count


async def test_a_new_file_is_accepted_with_a_queued_job_and_a_location(
    client: AsyncClient, root_client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)

    response = await client.post(
        f"/accounts/{account.id}/imports", files=csv_upload(TWO_ROWS, "april.csv"), headers=AUTH
    )

    assert response.status_code == 202
    body = response.json()
    assert response.headers["Location"] == f"/v1/import-jobs/{body['id']}"
    followed = await root_client.get(response.headers["Location"], headers=AUTH)
    assert (followed.status_code, followed.json()["id"]) == (200, body["id"])
    assert body == {
        "id": body["id"],
        "account_id": account.id,
        "filename": "april.csv",
        "size": len(csv_bytes(TWO_ROWS)),
        "status": "queued",
        "attempts": 0,
        "failures": 0,
        "created_at": ANY,
        "claimed_at": None,
        "finished_at": None,
        "batch_id": None,
        "result": None,
        "error": None,
    }


async def test_the_accepted_job_holds_the_raw_bytes_and_nothing_is_imported_yet(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    account_id = account.id

    response = await post(client, account_id)

    job_id = response.json()["id"]
    stored = await session.scalar(select(ImportJob.raw_bytes).where(ImportJob.id == job_id))
    batches = await session.scalar(select(func.count()).select_from(ImportBatch))
    assert stored == csv_bytes(TWO_ROWS)
    assert batches == 0


async def test_once_the_job_runs_it_reads_back_with_the_result(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    posted = await post(client, account.id)
    job_id = posted.json()["id"]

    assert await run_next(session, job_id) is RunOutcome.SUCCEEDED

    body = (await client.get(f"/import-jobs/{job_id}", headers=AUTH)).json()
    assert body["status"] == "succeeded"
    assert body["batch_id"] == body["result"]["batch_id"]
    assert (body["result"]["rows_read"], body["result"]["inserted"]) == (2, 2)
    assert body["error"] is None


async def test_a_rejected_file_ends_failed_with_its_status_code_and_message(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    broken = BEA_LINE.replace("190.60", "190.61")
    posted = await post(client, account.id, [HEADER, broken])
    job_id = posted.json()["id"]

    await run_next(session, job_id)

    body = (await client.get(f"/import-jobs/{job_id}", headers=AUTH)).json()
    assert body["status"] == "failed"
    assert body["error"]["status"] == 422
    assert body["error"]["code"] == "csv_format"
    assert "line 2" in body["error"]["message"]
    assert body["result"] is None
    stored = await session.scalar(select(ImportJob.raw_bytes).where(ImportJob.id == job_id))
    assert stored is None


async def test_a_file_already_imported_is_answered_200_at_once_with_no_job(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    first = await upload_and_run(client, session, account_id, csv_upload(TWO_ROWS))
    jobs = await job_count(session)

    again = await post(client, account_id)

    assert again.status_code == 200
    assert again.json()["already_imported"] is True
    assert again.json()["batch_id"] == first.json()["batch_id"]
    assert await job_count(session) == jobs


async def test_a_voided_file_is_answered_409_with_no_job(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    first = await upload_and_run(client, session, account_id, csv_upload(TWO_ROWS))
    await void_batch(session, first.json()["batch_id"], "bank restated")
    jobs = await job_count(session)

    again = await post(client, account_id)

    assert (again.status_code, error_of(again).code) == (409, "file_voided")
    assert "bank restated" in error_of(again).message
    assert await job_count(session) == jobs


@pytest.mark.parametrize("claimed", [False, True], ids=["queued", "running"])
async def test_the_same_file_while_its_job_is_in_flight_returns_that_job(
    client: AsyncClient, session: AsyncSession, claimed: bool
) -> None:
    account = await make_account(session)
    account_id = account.id
    first = await post(client, account_id)
    if claimed:
        assert await claim_job(session) is not None

    second = await post(client, account_id)

    assert second.status_code == 202
    assert second.json()["id"] == first.json()["id"]
    assert second.headers["Location"] == first.headers["Location"]
    assert await job_count(session) == 1


async def test_two_uploads_for_one_account_import_in_order_even_when_the_first_is_retried(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    account_id = account.id
    first_lines = [HEADER, BEA_LINE]
    second_lines = [HEADER, TRTP_LINE]
    first = (await post(client, account_id, first_lines)).json()
    second = (await post(client, account_id, second_lines)).json()
    failing = partial(import_csv, rows_importer=raising(RuntimeError("boom")))

    assert await run_next(session, importer=failing) is RunOutcome.RETRIED  # the first job
    assert await run_next(session) is None  # the second waits out the first's backoff
    await session.execute(update(ImportJob).values(run_after=func.clock_timestamp()))
    assert await run_next(session) is RunOutcome.SUCCEEDED  # the first job, now fine
    assert await run_next(session) is RunOutcome.SUCCEEDED  # then the second

    jobs = {
        job.id: job
        for job in (
            await session.scalars(select(ImportJob).execution_options(populate_existing=True))
        )
    }
    assert [jobs[first["id"]].status, jobs[second["id"]].status] == [ImportJobStatus.SUCCEEDED] * 2
    assert jobs[first["id"]].import_batch_id < jobs[second["id"]].import_batch_id  # type: ignore[operator]
    assert jobs[first["id"]].finished_at <= jobs[second["id"]].finished_at  # type: ignore[operator]


async def test_the_upload_needs_the_token(client: AsyncClient) -> None:
    response = await client.post("/accounts/1/imports", files=csv_upload(TWO_ROWS))

    assert response.status_code == 401


async def test_an_unknown_account_is_404_and_makes_no_job(
    client: AsyncClient, session: AsyncSession
) -> None:
    response = await post(client, 999_999)

    assert response.status_code == 404
    assert await job_count(session) == 0


async def test_a_bank_without_a_csv_profile_is_422_and_makes_no_job(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session, bank_name=BankName.ICS)

    response = await post(client, account.id)

    assert response.status_code == 422
    assert await job_count(session) == 0


async def test_an_oversized_file_is_413_and_makes_no_job(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = await make_account(session)
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 50)

    response = await post(client, account.id)

    assert (response.status_code, error_of(response).code) == (413, "payload_too_large")
    assert await job_count(session) == 0


async def test_undecodable_bytes_are_422_and_make_no_job(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)

    response = await client.post(
        f"/accounts/{account.id}/imports",
        files=bytes_upload(csv_bytes([HEADER, BEA_LINE]) + b"\x81"),
        headers=AUTH,
    )

    assert (response.status_code, error_of(response).code) == (422, "csv_encoding")
    assert await job_count(session) == 0


async def test_a_job_that_finished_between_check_and_insert_answers_from_its_batch(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = await make_account(session)
    account_id = account.id
    raw = csv_bytes(TWO_ROWS)
    calls = 0

    async def finished_in_between(*args: object) -> None:
        nonlocal calls
        calls += 1
        await make_import_batch(
            session, account, file_sha256=hashlib.sha256(raw).hexdigest(), inserted=2, rows_read=2
        )
        return None

    monkeypatch.setattr(main, "enqueue_import", finished_in_between)

    response = await post(client, account_id)

    assert response.status_code == 200
    assert response.json()["already_imported"] is True
    assert calls == 1
    assert await job_count(session) == 0


async def test_a_job_that_failed_between_check_and_insert_is_queued_again_once(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = await make_account(session)
    account_id = account.id
    calls = 0

    async def failed_in_between(*args: object) -> ImportJob | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return await real_enqueue(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(main, "enqueue_import", failed_in_between)

    response = await post(client, account_id)

    assert response.status_code == 202
    assert calls == 2
    assert await job_count(session) == 1


async def test_a_file_whose_job_keeps_finishing_is_a_409_asking_for_a_retry(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = await make_account(session)

    async def always_finished(*args: object) -> None:
        return None

    monkeypatch.setattr(main, "enqueue_import", always_finished)

    response = await post(client, account.id)

    assert (response.status_code, error_of(response).code) == (409, "import_changed")
    assert "retry" in error_of(response).message


def test_the_openapi_document_lists_200_and_202_with_the_location_header() -> None:
    operation = app.openapi()["paths"]["/v1/accounts/{account_id}/imports"]["post"]
    responses = operation["responses"]

    assert {"200", "202"} <= set(responses)
    assert "Location" in responses["202"]["headers"]
    schema = responses["202"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/ImportJobRead"}
    assert responses["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ImportResult"
    }


@pytest.mark.asyncio(loop_scope="session")
async def test_an_upload_over_the_real_engine_is_imported_by_a_running_worker(
    real: RealDb,
) -> None:
    account_id = await real.account()
    worker = Worker()
    start(real, worker)
    await asyncio.wait_for(worker.idle.wait(), 5)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/v1") as client:
        response = await client.post(
            f"/accounts/{account_id}/imports", files=csv_upload(TWO_ROWS), headers=AUTH
        )
        assert response.status_code == 202
        job_id = response.json()["id"]
        await until(lambda: succeeded(real, job_id), 5)
        location = response.headers["Location"].removeprefix("/v1")
        body = (await client.get(location, headers=AUTH)).json()

    assert body["status"] == "succeeded"
    assert body["result"]["inserted"] == 2
    worker.stop()
