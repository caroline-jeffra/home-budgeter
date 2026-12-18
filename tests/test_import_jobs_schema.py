"""Tests for the import job table: one in-flight job per file, and the row checks."""

from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ImportJob, ImportJobStatus
from tests.factories import make_account, make_import_batch, make_import_job

ERROR = {"status": 422, "code": "csv_format", "message": "bad row", "details": None}
RESULT = {"batch_id": 1}
CLAIMED = datetime(2026, 12, 10, 12, 0)


async def test_a_second_in_flight_job_for_the_same_file_is_refused(session: AsyncSession) -> None:
    account = await make_account(session)
    job = await make_import_job(session, account)

    with pytest.raises(IntegrityError, match="uq_import_jobs_in_flight"):
        await make_import_job(session, account, file_sha256=job.file_sha256)


async def test_a_running_job_also_blocks_the_same_file(session: AsyncSession) -> None:
    account = await make_account(session)
    job = await make_import_job(
        session, account, status=ImportJobStatus.RUNNING, claimed_at=CLAIMED
    )

    with pytest.raises(IntegrityError, match="uq_import_jobs_in_flight"):
        await make_import_job(session, account, file_sha256=job.file_sha256)


async def test_a_new_job_is_allowed_once_the_first_has_failed(session: AsyncSession) -> None:
    account = await make_account(session)
    first = await make_import_job(session, account)
    first.status = ImportJobStatus.FAILED
    first.raw_bytes = None
    first.error = ERROR
    await session.flush()

    second = await make_import_job(session, account, file_sha256=first.file_sha256)

    assert second.id != first.id


async def test_the_same_file_for_another_account_is_allowed(session: AsyncSession) -> None:
    first = await make_import_job(session)
    other = await make_account(session)

    second = await make_import_job(session, other, file_sha256=first.file_sha256)

    assert second.account_id != first.account_id


@pytest.mark.parametrize(
    ("fields", "check"),
    [
        ({"raw_bytes": None}, "raw_bytes_while_in_flight"),
        ({"status": ImportJobStatus.FAILED, "error": ERROR}, "raw_bytes_while_in_flight"),
        ({"result": RESULT}, "result_and_batch_when_succeeded"),
        (
            {"status": ImportJobStatus.RUNNING, "claimed_at": CLAIMED, "result": RESULT},
            "result_and_batch_when_succeeded",
        ),
        (
            {"status": ImportJobStatus.SUCCEEDED, "raw_bytes": None},
            "result_and_batch_when_succeeded",
        ),
        ({"status": ImportJobStatus.FAILED, "raw_bytes": None}, "failed_has_error"),
        ({"failures": 4}, "failures_in_range"),
        ({"failures": -1}, "failures_in_range"),
        ({"status": ImportJobStatus.RUNNING}, "running_is_claimed"),
    ],
)
async def test_a_row_that_breaks_a_check_is_refused(
    session: AsyncSession, fields: dict[str, Any], check: str
) -> None:
    account = await make_account(session)

    with pytest.raises(IntegrityError, match=check):
        await make_import_job(session, account, **fields)


async def test_a_succeeded_job_cannot_carry_an_error(session: AsyncSession) -> None:
    account = await make_account(session)
    batch = await make_import_batch(session, account)

    with pytest.raises(IntegrityError, match="succeeded_has_no_error"):
        await make_import_job(
            session,
            account,
            status=ImportJobStatus.SUCCEEDED,
            raw_bytes=None,
            result=RESULT,
            import_batch_id=batch.id,
            error=ERROR,
        )


async def test_a_succeeded_job_needs_its_batch(session: AsyncSession) -> None:
    account = await make_account(session)

    with pytest.raises(IntegrityError, match="result_and_batch_when_succeeded"):
        await make_import_job(
            session, account, status=ImportJobStatus.SUCCEEDED, raw_bytes=None, result=RESULT
        )


async def test_a_succeeded_job_with_its_batch_and_no_bytes_is_allowed(
    session: AsyncSession,
) -> None:
    account = await make_account(session)
    batch = await make_import_batch(session, account)

    job = await make_import_job(
        session,
        account,
        status=ImportJobStatus.SUCCEEDED,
        raw_bytes=None,
        result=RESULT,
        import_batch_id=batch.id,
    )

    assert job.status is ImportJobStatus.SUCCEEDED


async def test_a_queued_job_may_carry_the_error_of_its_last_run(session: AsyncSession) -> None:
    job = await make_import_job(session, error=ERROR, failures=1)

    assert job.error == ERROR


async def test_a_new_job_starts_queued_and_due_with_no_attempts(session: AsyncSession) -> None:
    job = await make_import_job(session)
    await session.refresh(job, ["attempts", "failures", "run_after", "created_at"])

    assert (job.attempts, job.failures) == (0, 0)
    assert job.run_after is not None
    assert job.created_at is not None


async def test_loading_a_job_does_not_load_its_bytes(session: AsyncSession) -> None:
    job = await make_import_job(session, raw_bytes=b"secret")
    session.expunge(job)

    loaded = await session.scalar(select(ImportJob).where(ImportJob.id == job.id))

    assert loaded is not None
    assert "raw_bytes" in inspect(loaded).unloaded
