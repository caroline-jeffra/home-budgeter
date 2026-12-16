"""Tests for the import queue: enqueueing, claiming, retries, the lease and the fences."""

from datetime import date

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.continuity import ChainBreak
from app.errors import (
    BalanceConflict,
    BalanceConflictDetails,
    BalanceConflictItem,
    ErrorCode,
    StatementChainDetails,
)
from app.ingest import Disagreement
from app.jobs import (
    LEASE_EXPIRED_DETAIL,
    ClaimedJob,
    claim_job,
    enqueue_import,
    fail_counted,
    fail_job,
    requeue_busy,
    succeed_job,
)
from app.models import ImportJob, ImportJobStatus
from app.schemas import ImportJobError, ImportResult
from tests.factories import make_account, make_import_batch, make_import_job

RUNNING = ImportJobStatus.RUNNING
QUEUED = ImportJobStatus.QUEUED
FAILED = ImportJobStatus.FAILED


async def due_in(session: AsyncSession, job: ImportJob) -> float:
    """Seconds until the job is due, by the database's clock; negative once it is due."""
    seconds = await session.scalar(
        text(
            "SELECT extract(epoch FROM run_after - clock_timestamp()) FROM import_jobs WHERE id=:i"
        ),
        {"i": job.id},
    )
    assert seconds is not None
    return float(seconds)


async def shift(session: AsyncSession, job: ImportJob, column: str, interval: str) -> None:
    """Moves one of the job's times to the database's clock plus an interval, without sleeping."""
    await session.execute(
        text(
            f"UPDATE import_jobs SET {column} = clock_timestamp() + CAST(:iv AS interval) "
            "WHERE id = :i"
        ),
        {"iv": interval, "i": job.id},
    )


async def make_due(session: AsyncSession, job: ImportJob) -> None:
    """Backdates the job's due time so it can be claimed now."""
    await shift(session, job, "run_after", "-1 second")


async def make_lease_over(session: AsyncSession, job: ImportJob) -> None:
    """Backdates the job's claim past the 2 minute lease."""
    await shift(session, job, "claimed_at", "-3 minutes")


async def reload(session: AsyncSession, job: ImportJob) -> ImportJob:
    """Reads the job again from the database, for the columns the queue wrote."""
    await session.refresh(job)
    return job


async def claimed(session: AsyncSession, job: ImportJob) -> ClaimedJob:
    """Claims the job, which must be the next one."""
    claim = await claim_job(session)
    assert claim is not None
    assert claim.id == job.id
    return claim


def a_result(batch_id: int, account_id: int) -> ImportResult:
    """An import result with every kind of nested value, to compare its stored JSON form."""
    return ImportResult(
        account_id=account_id,
        rows_read=3,
        inserted=2,
        skipped=1,
        batch_id=batch_id,
        already_imported=False,
        gaps_opened=[
            ChainBreak(
                transaction_id=7,
                booked_on=date(2026, 3, 1),
                import_batch_id=batch_id,
                expected_before_cents=100,
                actual_before_cents=90,
            )
        ],
        gaps_closed=[],
        cosmetic_matches=0,
        real_disagreements=1,
        disagreements=[
            Disagreement(
                booked_on=date(2026, 3, 2),
                amount_cents=-500,
                line_no=4,
                stored_description="Albert Heijn",
                incoming_description="AH 1234",
            )
        ],
        categorized=1,
    )


async def test_enqueueing_the_same_file_twice_returns_one_job(session: AsyncSession) -> None:
    account = await make_account(session)

    first = await enqueue_import(session, account.id, "a.csv", b"same bytes")
    second = await enqueue_import(session, account.id, "b.csv", b"same bytes")

    assert first is not None
    assert second is not None
    assert second.id == first.id
    count = await session.scalar(text("SELECT count(*) FROM import_jobs"))
    assert count == 1


async def test_an_enqueued_job_is_queued_with_its_bytes(session: AsyncSession) -> None:
    account = await make_account(session)

    job = await enqueue_import(session, account.id, "a.csv", b"hello")

    assert job is not None
    assert (job.status, job.filename, job.size, job.attempts, job.failures) == (
        QUEUED,
        "a.csv",
        5,
        0,
        0,
    )
    raw = await session.scalar(select(ImportJob.raw_bytes).where(ImportJob.id == job.id))
    assert raw == b"hello"


async def test_a_file_whose_job_failed_can_be_enqueued_again(session: AsyncSession) -> None:
    account = await make_account(session)
    first = await enqueue_import(session, account.id, "a.csv", b"bytes")
    assert first is not None
    await make_due(session, first)
    assert await fail_job(
        session, await claimed(session, first), 422, ErrorCode.CSV_FORMAT, "bad row"
    )

    second = await enqueue_import(session, account.id, "a.csv", b"bytes")

    assert second is not None
    assert second.id != first.id


async def test_a_claim_takes_the_lowest_id_due_job(session: AsyncSession) -> None:
    account = await make_account(session)
    first = await make_import_job(session, account)
    other = await make_account(session)
    await make_import_job(session, other)

    claim = await claim_job(session)

    assert claim == ClaimedJob(id=first.id, attempt=1)
    job = await reload(session, first)
    assert (job.status, job.attempts, job.claimed_at is not None) == (RUNNING, 1, True)


async def test_a_claim_skips_a_job_that_is_not_yet_due(session: AsyncSession) -> None:
    waiting = await make_import_job(session)
    await shift(session, waiting, "run_after", "1 hour")
    ready = await make_import_job(session)

    claim = await claim_job(session)

    assert claim is not None
    assert claim.id == ready.id


async def test_a_claim_with_nothing_due_returns_none(session: AsyncSession) -> None:
    waiting = await make_import_job(session)
    await shift(session, waiting, "run_after", "1 hour")

    assert await claim_job(session) is None


async def test_a_job_waits_while_an_earlier_one_for_its_account_is_in_backoff(
    session: AsyncSession,
) -> None:
    account = await make_account(session)
    first = await make_import_job(session, account)
    second = await make_import_job(session, account)
    other_account = await make_account(session)
    elsewhere = await make_import_job(session, other_account)
    claim = await claimed(session, first)
    await fail_counted(session, claim, 500, ErrorCode.INTERNAL, "boom")  # queued again, 10 s out

    taken = await claim_job(session)

    assert taken is not None
    assert taken.id == elsewhere.id
    assert await claim_job(session) is None
    assert (await reload(session, second)).status is QUEUED


async def test_a_job_waits_while_an_earlier_one_for_its_account_is_running(
    session: AsyncSession,
) -> None:
    account = await make_account(session)
    first = await make_import_job(session, account)
    second = await make_import_job(session, account)
    await claimed(session, first)

    assert await claim_job(session) is None

    assert (await reload(session, second)).status is QUEUED


async def test_the_later_job_is_claimed_once_the_earlier_one_finishes(
    session: AsyncSession,
) -> None:
    account = await make_account(session)
    first = await make_import_job(session, account)
    second = await make_import_job(session, account)
    assert await fail_job(
        session, await claimed(session, first), 422, ErrorCode.CSV_FORMAT, "bad row"
    )

    claim = await claim_job(session)

    assert claim is not None
    assert claim.id == second.id


async def test_counted_failures_requeue_at_10_then_60_seconds_and_the_third_is_final(
    session: AsyncSession,
) -> None:
    job = await make_import_job(session)

    assert (
        await fail_counted(session, await claimed(session, job), 500, ErrorCode.INTERNAL, "first")
        is QUEUED
    )
    job = await reload(session, job)
    assert (job.failures, job.attempts) == (1, 1)
    assert 9 < await due_in(session, job) <= 10
    assert job.error == {"status": 500, "code": "internal", "message": "first", "details": None}

    await make_due(session, job)
    assert (
        await fail_counted(session, await claimed(session, job), 500, ErrorCode.INTERNAL, "second")
        is QUEUED
    )
    job = await reload(session, job)
    assert (job.failures, job.attempts) == (2, 2)
    assert 59 < await due_in(session, job) <= 60

    await make_due(session, job)
    assert (
        await fail_counted(session, await claimed(session, job), 409, ErrorCode.CONFLICT, "third")
        is FAILED
    )
    job = await reload(session, job)
    assert (job.status, job.failures, job.attempts) == (FAILED, 3, 3)
    assert job.error == {"status": 409, "code": "conflict", "message": "third", "details": None}
    assert job.finished_at is not None
    raw = await session.scalar(select(ImportJob.raw_bytes).where(ImportJob.id == job.id))
    assert raw is None


async def test_a_queued_retry_keeps_its_bytes(session: AsyncSession) -> None:
    job = await make_import_job(session, raw_bytes=b"keep me")
    await fail_counted(session, await claimed(session, job), 500, ErrorCode.INTERNAL, "boom")

    raw = await session.scalar(select(ImportJob.raw_bytes).where(ImportJob.id == job.id))

    assert raw == b"keep me"


async def test_a_busy_lock_requeues_without_counting_a_failure(session: AsyncSession) -> None:
    job = await make_import_job(session)

    assert await requeue_busy(session, await claimed(session, job))

    job = await reload(session, job)
    assert (job.status, job.failures, job.attempts) == (QUEUED, 0, 1)
    assert 9 < await due_in(session, job) <= 10


async def test_a_permanent_failure_counts_nothing_and_clears_the_bytes(
    session: AsyncSession,
) -> None:
    job = await make_import_job(session)
    conflict = BalanceConflict(
        message="disagrees",
        conflicts=[
            BalanceConflictItem(
                booked_on=date(2026, 3, 1), expected_before_cents=1, actual_before_cents=2
            )
        ],
    )

    assert await fail_job(
        session, await claimed(session, job), 409, ErrorCode.BALANCE_CONFLICT, conflict
    )

    job = await reload(session, job)
    assert (job.status, job.failures) == (FAILED, 0)
    assert ImportJobError.model_validate(job.error) == ImportJobError(
        status=409,
        code=ErrorCode.BALANCE_CONFLICT,
        message="disagrees",
        details=BalanceConflictDetails(conflicts=conflict.conflicts),
    )
    assert job.finished_at is not None


async def test_a_failure_with_typed_details_stores_them(session: AsyncSession) -> None:
    job = await make_import_job(session)
    chain = StatementChainDetails(
        neighbour_volgnummer=6,
        neighbour_statement_date=date(2026, 6, 15),
        expected_balance_cents=-1000,
        actual_balance_cents=-2000,
    )

    assert await fail_job(
        session,
        await claimed(session, job),
        409,
        ErrorCode.STATEMENT_CHAIN,
        "does not continue",
        chain,
    )

    job = await reload(session, job)
    assert ImportJobError.model_validate(job.error) == ImportJobError(
        status=409, code=ErrorCode.STATEMENT_CHAIN, message="does not continue", details=chain
    )


async def test_a_job_past_its_lease_is_reclaimed_with_a_failure_counted(
    session: AsyncSession,
) -> None:
    job = await make_import_job(session)
    await claimed(session, job)
    await make_lease_over(session, job)

    claim = await claim_job(session)

    assert claim == ClaimedJob(id=job.id, attempt=2)
    job = await reload(session, job)
    assert (job.status, job.failures, job.attempts) == (RUNNING, 1, 2)
    assert job.error == {
        "status": 500,
        "code": "internal",
        "message": LEASE_EXPIRED_DETAIL,
        "details": None,
    }


async def test_a_job_within_its_lease_is_not_reclaimed(session: AsyncSession) -> None:
    job = await make_import_job(session)
    await claimed(session, job)

    assert await claim_job(session) is None


async def test_a_job_past_its_lease_for_the_third_time_fails_without_running(
    session: AsyncSession,
) -> None:
    account = await make_account(session)
    job = await make_import_job(session, account, failures=2)
    behind = await make_import_job(session, account)
    claim = await claim_job(session)
    assert claim is not None
    assert claim.id == job.id
    await make_lease_over(session, job)

    taken = await claim_job(session)

    job = await reload(session, job)
    assert (job.status, job.failures, job.attempts) == (FAILED, 3, 1)
    assert job.error == {
        "status": 500,
        "code": "internal",
        "message": LEASE_EXPIRED_DETAIL,
        "details": None,
    }
    raw = await session.scalar(select(ImportJob.raw_bytes).where(ImportJob.id == job.id))
    assert raw is None
    assert taken == ClaimedJob(id=behind.id, attempt=1)


async def test_every_outcome_write_with_a_stale_attempt_changes_nothing(
    session: AsyncSession,
) -> None:
    job = await make_import_job(session)
    await claimed(session, job)
    await make_lease_over(session, job)
    await claim_job(session)  # attempt 2 now holds the job
    stale = ClaimedJob(id=job.id, attempt=1)
    before = await reload(session, job)
    snapshot = (before.status, before.attempts, before.failures, before.error, before.result)
    batch = await make_import_batch(
        session, await session.get_one(type(await make_account(session)), job.account_id)
    )

    assert not await succeed_job(session, stale, a_result(batch.id, job.account_id))
    assert not await fail_job(session, stale, 422, ErrorCode.CSV_FORMAT, "bad row")
    assert await fail_counted(session, stale, 500, ErrorCode.INTERNAL, "boom") is None
    assert not await requeue_busy(session, stale)

    after = await reload(session, job)
    assert (after.status, after.attempts, after.failures, after.error, after.result) == snapshot
    raw = await session.scalar(select(ImportJob.raw_bytes).where(ImportJob.id == job.id))
    assert raw == b"x"


async def test_an_outcome_write_on_a_job_that_is_not_running_changes_nothing(
    session: AsyncSession,
) -> None:
    job = await make_import_job(session)
    stale = ClaimedJob(id=job.id, attempt=0)

    assert not await fail_job(session, stale, 422, ErrorCode.CSV_FORMAT, "bad row")
    assert await fail_counted(session, stale, 500, ErrorCode.INTERNAL, "boom") is None
    assert not await requeue_busy(session, stale)

    assert (await reload(session, job)).status is QUEUED


async def test_a_stored_result_reads_back_as_the_schemas_json_form(session: AsyncSession) -> None:
    account = await make_account(session)
    batch = await make_import_batch(session, account)
    job = await make_import_job(session, account)
    result = a_result(batch.id, account.id)

    assert await succeed_job(session, await claimed(session, job), result)

    job = await reload(session, job)
    assert (job.status, job.import_batch_id, job.error) == (
        ImportJobStatus.SUCCEEDED,
        batch.id,
        None,
    )
    assert job.result == result.model_dump(mode="json")
    assert job.result is not None
    assert job.result["gaps_opened"][0]["booked_on"] == "2026-03-01"
    assert ImportResult.model_validate(job.result) == result
    raw = await session.scalar(select(ImportJob.raw_bytes).where(ImportJob.id == job.id))
    assert raw is None


async def test_the_database_clock_moves_inside_a_transaction(session: AsyncSession) -> None:
    job = await make_import_job(session)
    await session.execute(update(ImportJob).where(ImportJob.id == job.id).values(failures=0))

    first = await session.scalar(text("SELECT clock_timestamp()"))
    second = await session.scalar(text("SELECT clock_timestamp()"))

    assert first is not None
    assert second is not None
    assert second > first


@pytest.mark.parametrize("attempts", [0, 5])
async def test_the_attempt_number_only_ever_goes_up(session: AsyncSession, attempts: int) -> None:
    job = await make_import_job(session, attempts=attempts)

    claim = await claim_job(session)

    assert claim == ClaimedJob(id=job.id, attempt=attempts + 1)
