"""Tests for the import job read endpoints."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import engine
from app.models import ImportJob, ImportJobStatus
from app.schemas import ImportResult
from tests.error_helpers import error_of
from tests.factories import make_account, make_import_batch, make_import_job

AUTH = {"Authorization": f"Bearer {settings.api_token}"}

ERROR = {
    "status": 422,
    "code": "csv_format",
    "message": "line 2: bad row",
    "details": None,
}
CONFLICT_ERROR = {
    "status": 409,
    "code": "balance_conflict",
    "message": "The file disagrees with stored rows where they overlap.",
    "details": {
        "conflicts": [
            {"booked_on": "2026-08-08", "expected_before_cents": 1, "actual_before_cents": 2}
        ],
    },
}
CLAIMED = datetime(2026, 12, 10, 12, 0)


def result_for(account_id: int, batch_id: int) -> dict[str, object]:
    """The JSON form of a stored import result."""
    return ImportResult(
        account_id=account_id,
        rows_read=2,
        inserted=2,
        skipped=0,
        batch_id=batch_id,
        already_imported=False,
        gaps_opened=[],
        gaps_closed=[],
        cosmetic_matches=0,
        real_disagreements=0,
        disagreements=[],
        categorized=0,
    ).model_dump(mode="json")


@contextmanager
def statements() -> Iterator[list[str]]:
    """Collects the SQL the engine runs while the block is open."""
    seen: list[str] = []

    def record(conn: object, cursor: object, statement: str, *args: object) -> None:
        seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


async def test_a_queued_job_is_serialized_without_result_or_error(
    client: AsyncClient, session: AsyncSession
) -> None:
    job = await make_import_job(session, filename="march.csv", size=1)

    response = await client.get(f"/import-jobs/{job.id}", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body == {
        "id": job.id,
        "account_id": job.account_id,
        "filename": "march.csv",
        "size": 1,
        "status": "queued",
        "attempts": 0,
        "failures": 0,
        "created_at": body["created_at"],
        "claimed_at": None,
        "finished_at": None,
        "batch_id": None,
        "result": None,
        "error": None,
    }
    assert "raw_bytes" not in body


async def test_a_running_job_shows_its_claim(client: AsyncClient, session: AsyncSession) -> None:
    job = await make_import_job(
        session, status=ImportJobStatus.RUNNING, attempts=1, claimed_at=CLAIMED
    )

    body = (await client.get(f"/import-jobs/{job.id}", headers=AUTH)).json()

    assert (body["status"], body["attempts"], body["claimed_at"]) == (
        "running",
        1,
        "2026-12-10T12:00:00",
    )
    assert body["result"] is None


async def test_a_succeeded_job_shows_its_result_and_batch(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    batch = await make_import_batch(session, account)
    job = await make_import_job(
        session,
        account,
        status=ImportJobStatus.SUCCEEDED,
        raw_bytes=None,
        import_batch_id=batch.id,
        result=result_for(account.id, batch.id),
        finished_at=CLAIMED,
    )

    body = (await client.get(f"/import-jobs/{job.id}", headers=AUTH)).json()

    assert body["status"] == "succeeded"
    assert body["batch_id"] == batch.id
    assert body["result"] == result_for(account.id, batch.id)
    assert body["error"] is None
    assert body["finished_at"] == "2026-12-10T12:00:00"


async def test_a_failed_job_shows_its_error(client: AsyncClient, session: AsyncSession) -> None:
    job = await make_import_job(
        session, status=ImportJobStatus.FAILED, raw_bytes=None, error=ERROR, failures=0
    )

    body = (await client.get(f"/import-jobs/{job.id}", headers=AUTH)).json()

    assert body["status"] == "failed"
    assert body["error"] == ERROR
    assert body["result"] is None
    assert body["batch_id"] is None


async def test_a_failed_job_shows_a_balance_conflict_as_its_details(
    client: AsyncClient, session: AsyncSession
) -> None:
    job = await make_import_job(
        session, status=ImportJobStatus.FAILED, raw_bytes=None, error=CONFLICT_ERROR
    )

    body = (await client.get(f"/import-jobs/{job.id}", headers=AUTH)).json()

    assert body["error"] == CONFLICT_ERROR


async def test_a_requeued_job_carries_the_error_of_its_last_run(
    client: AsyncClient, session: AsyncSession
) -> None:
    job = await make_import_job(session, failures=1, attempts=1, error=ERROR)

    body = (await client.get(f"/import-jobs/{job.id}", headers=AUTH)).json()

    assert (body["status"], body["failures"], body["error"]) == ("queued", 1, ERROR)


async def test_an_unknown_job_is_404(client: AsyncClient) -> None:
    response = await client.get("/import-jobs/999999", headers=AUTH)

    assert response.status_code == 404
    assert error_of(response).message == "No import job with id 999999"


@pytest.mark.parametrize("path", ["/import-jobs", "/import-jobs/1"])
async def test_the_job_endpoints_need_the_token(client: AsyncClient, path: str) -> None:
    assert (await client.get(path)).status_code == 401


async def test_jobs_are_listed_newest_first(client: AsyncClient, session: AsyncSession) -> None:
    first = await make_import_job(session)
    second = await make_import_job(session)
    third = await make_import_job(session)

    body = (await client.get("/import-jobs", headers=AUTH)).json()

    assert [job["id"] for job in body["items"]] == [third.id, second.id, first.id]


async def test_the_list_filters_by_status(client: AsyncClient, session: AsyncSession) -> None:
    await make_import_job(session)
    failed = await make_import_job(
        session, status=ImportJobStatus.FAILED, raw_bytes=None, error=ERROR
    )

    body = (await client.get("/import-jobs", params={"status": "failed"}, headers=AUTH)).json()

    assert [job["id"] for job in body["items"]] == [failed.id]


async def test_the_list_filters_by_account(client: AsyncClient, session: AsyncSession) -> None:
    account = await make_account(session)
    mine = await make_import_job(session, account)
    await make_import_job(session)

    body = (
        await client.get("/import-jobs", params={"account_id": account.id}, headers=AUTH)
    ).json()

    assert [job["id"] for job in body["items"]] == [mine.id]


async def test_the_list_combines_both_filters(client: AsyncClient, session: AsyncSession) -> None:
    account = await make_account(session)
    await make_import_job(session, account)
    failed = await make_import_job(
        session, account, status=ImportJobStatus.FAILED, raw_bytes=None, error=ERROR
    )
    await make_import_job(session, status=ImportJobStatus.FAILED, raw_bytes=None, error=ERROR)

    response = await client.get(
        "/import-jobs", params={"status": "failed", "account_id": account.id}, headers=AUTH
    )

    assert [job["id"] for job in response.json()["items"]] == [failed.id]


async def test_the_list_is_capped_at_limit(client: AsyncClient, session: AsyncSession) -> None:
    for _ in range(3):
        await make_import_job(session)

    body = (await client.get("/import-jobs", params={"limit": 2}, headers=AUTH)).json()

    assert len(body["items"]) == 2


@pytest.mark.parametrize("limit", [0, 1001, -1])
async def test_a_limit_out_of_bounds_is_422(client: AsyncClient, limit: int) -> None:
    response = await client.get("/import-jobs", params={"limit": limit}, headers=AUTH)

    assert response.status_code == 422


async def test_the_largest_limit_is_accepted(client: AsyncClient) -> None:
    response = await client.get("/import-jobs", params={"limit": 1000}, headers=AUTH)

    assert response.status_code == 200


async def test_an_unknown_status_is_422(client: AsyncClient) -> None:
    response = await client.get("/import-jobs", params={"status": "paused"}, headers=AUTH)

    assert response.status_code == 422


async def test_an_account_id_out_of_range_is_422(client: AsyncClient) -> None:
    response = await client.get("/import-jobs", params={"account_id": 0}, headers=AUTH)

    assert response.status_code == 422


async def test_listing_does_not_load_file_bytes(client: AsyncClient, session: AsyncSession) -> None:
    await make_import_job(session, raw_bytes=b"secret bytes")
    session.expunge_all()

    with statements() as seen:
        listed = await client.get("/import-jobs", headers=AUTH)
        single = await client.get(f"/import-jobs/{listed.json()['items'][0]['id']}", headers=AUTH)

    assert listed.status_code == single.status_code == 200
    jobs = [sql for sql in seen if "FROM import_jobs" in sql]
    assert len(jobs) == 2
    assert not any("raw_bytes" in sql for sql in jobs)
    assert "secret" not in listed.text + single.text


async def test_a_stored_job_still_lists_after_the_row_is_reloaded(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    batch = await make_import_batch(session, account)
    job = await make_import_job(
        session,
        account,
        status=ImportJobStatus.SUCCEEDED,
        raw_bytes=None,
        import_batch_id=batch.id,
        result=result_for(account.id, batch.id),
    )
    session.expunge_all()

    body = (await client.get("/import-jobs", headers=AUTH)).json()

    assert body["items"][0]["id"] == job.id
    assert body["items"][0]["result"]["batch_id"] == batch.id
    assert isinstance(await session.get(ImportJob, job.id), ImportJob)


async def test_a_stored_result_without_the_statement_fields_reads_with_their_defaults(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session)
    batch = await make_import_batch(session, account)
    old = result_for(account.id, batch.id)
    for key in ("volgnummer", "transfers_matched", "unmatched_card_payment_count"):
        del old[key]
    job = await make_import_job(
        session,
        account,
        status=ImportJobStatus.SUCCEEDED,
        raw_bytes=None,
        import_batch_id=batch.id,
        result=old,
        finished_at=CLAIMED,
    )

    body = (await client.get(f"/import-jobs/{job.id}", headers=AUTH)).json()

    assert body["result"] == result_for(account.id, batch.id)
    assert (
        body["result"]["volgnummer"],
        body["result"]["transfers_matched"],
        body["result"]["unmatched_card_payment_count"],
    ) == (None, 0, 0)


async def test_a_failed_job_shows_a_statement_chain_as_its_details(
    client: AsyncClient, session: AsyncSession
) -> None:
    error = {
        "status": 409,
        "code": "statement_chain",
        "message": "The statement does not continue its neighbour.",
        "details": {
            "neighbour_volgnummer": 6,
            "neighbour_statement_date": "2026-06-15",
            "expected_balance_cents": -1000,
            "actual_balance_cents": -2000,
        },
    }
    job = await make_import_job(session, status=ImportJobStatus.FAILED, raw_bytes=None, error=error)

    body = (await client.get(f"/import-jobs/{job.id}", headers=AUTH)).json()

    assert body["error"] == error
