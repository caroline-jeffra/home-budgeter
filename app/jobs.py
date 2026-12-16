"""The Postgres-backed import queue: enqueue, claim and the fenced outcome writes.

Every function takes a session and leaves committing to its caller, so a caller decides
what commits together. Every stored time and every due or lease comparison uses the
database's `clock_timestamp()`, never Python's clock and never `now()`, which stands
still inside a transaction."""

import hashlib
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Float, Text, case, cast, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import BalanceConflict, BalanceConflictDetails, ErrorCode, ErrorDetails
from app.models import ImportJob, ImportJobStatus
from app.schemas import ImportJobError, ImportResult

CHANNEL = "import_jobs"
"""The NOTIFY channel a committed enqueue wakes workers on."""
LEASE_SECONDS = 120
"""How long a claim stands before a worker whose connection is gone loses the job."""
MAX_FAILURES = 3
FIRST_RETRY_SECONDS = 10
SECOND_RETRY_SECONDS = 60
BUSY_RETRY_SECONDS = 10
LEASE_EXPIRED_DETAIL = "the worker stopped while running this import"

IN_FLIGHT = (ImportJobStatus.QUEUED, ImportJobStatus.RUNNING)

# A job is blocked while an earlier job of the same account is still in flight, so one
# account's uploads import strictly in id order.
UNBLOCKED_SQL = """
    NOT EXISTS (
        SELECT 1 FROM import_jobs earlier
        WHERE earlier.account_id = j.account_id
          AND earlier.id < j.id
          AND earlier.status IN ('queued', 'running')
    )
"""

# A job is claimable when it is unblocked and due, or running with a claim past the lease.
CLAIMABLE_SQL = f"""
    (
        (j.status = 'queued' AND j.run_after <= clock_timestamp())
        OR (
            j.status = 'running'
            AND j.claimed_at <= clock_timestamp() - make_interval(secs => :lease)
        )
    )
    AND {UNBLOCKED_SQL}
"""

_NEXT_CLAIMABLE = text(
    f"""
    SELECT min(
        greatest(
            extract(epoch FROM (
                CASE j.status
                    WHEN 'queued' THEN j.run_after
                    ELSE j.claimed_at + make_interval(secs => :lease)
                END
            ) - clock_timestamp()),
            0
        )
    )
    FROM import_jobs j
    WHERE j.status IN ('queued', 'running') AND {UNBLOCKED_SQL}
    """
)

_CLAIM_ONE = text(
    f"""
    SELECT j.id, j.status, j.failures FROM import_jobs j
    WHERE {CLAIMABLE_SQL}
      AND (CAST(:only AS integer) IS NULL OR j.id = :only)
    ORDER BY j.id
    LIMIT 1
    FOR UPDATE OF j SKIP LOCKED
    """
)


@dataclass(frozen=True)
class ClaimedJob:
    """A job a worker has started running, and the attempt number that fences its outcome."""

    id: int
    attempt: int


def error_json(
    status: int, code: ErrorCode, detail: str | BalanceConflict, details: ErrorDetails = None
) -> dict[str, Any]:
    """The JSON form stored in `import_jobs.error`: the error body the import would answer.

    A balance conflict supplies its own details; for a text detail they are `details`."""
    if isinstance(detail, str):
        message = detail
    else:
        message, details = detail.message, BalanceConflictDetails(conflicts=detail.conflicts)
    return ImportJobError(status=status, code=code, message=message, details=details).model_dump(
        mode="json"
    )


async def enqueue_import(
    session: AsyncSession, account_id: int, filename: str, raw: bytes
) -> ImportJob | None:
    """Queues one upload and wakes workers once it commits, or returns the job already in flight.

    One statement inserts the job and, only if a row went in, calls `pg_notify`; the
    notification is sent only if the transaction commits. When the same file is already
    queued or running, nothing is inserted and that job is returned. Returns None when
    that job finished in between: the caller looks the file up as a stored batch again."""
    inserted = (
        insert(ImportJob)
        .values(
            account_id=account_id,
            filename=filename,
            size=len(raw),
            file_sha256=hashlib.sha256(raw).hexdigest(),
            raw_bytes=raw,
        )
        .on_conflict_do_nothing(
            index_elements=[ImportJob.account_id, ImportJob.file_sha256],
            index_where=text("status IN ('queued', 'running')"),
        )
        .returning(ImportJob.id)
        .cte("inserted")
    )
    row = (
        await session.execute(
            select(inserted.c.id, func.pg_notify(CHANNEL, cast(inserted.c.id, Text)))
        )
    ).first()
    if row is not None:
        return await session.get(ImportJob, row.id)
    in_flight: ImportJob | None = await session.scalar(
        select(ImportJob).where(
            ImportJob.account_id == account_id,
            ImportJob.file_sha256 == hashlib.sha256(raw).hexdigest(),
            ImportJob.status.in_(IN_FLIGHT),
        )
    )
    return in_flight


async def claim_job(session: AsyncSession, only: int | None = None) -> ClaimedJob | None:
    """Claims the lowest-id claimable job, skipping rows another worker has locked.

    `only` restricts the claim to one job id, for running a specific job.

    Sets it running, adds one to `attempts` and stamps the claim time; the caller commits,
    so `running` is visible before the import starts. A job found past its lease first
    gets one failure counted, and when that is the third it is failed without being run
    and the next claimable job is taken instead."""
    while True:
        row = (await session.execute(_CLAIM_ONE, {"lease": LEASE_SECONDS, "only": only})).first()
        if row is None:
            return None
        job_id, status, failures = row
        values: dict[str, Any] = {
            "status": ImportJobStatus.RUNNING,
            "attempts": ImportJob.attempts + 1,
            "claimed_at": func.clock_timestamp(),
        }
        if status == ImportJobStatus.RUNNING:
            values["failures"] = ImportJob.failures + 1
            values["error"] = error_json(500, ErrorCode.INTERNAL, LEASE_EXPIRED_DETAIL)
            if failures + 1 >= MAX_FAILURES:
                values = {
                    "status": ImportJobStatus.FAILED,
                    "failures": ImportJob.failures + 1,
                    "error": values["error"],
                    "raw_bytes": None,
                    "finished_at": func.clock_timestamp(),
                }
        claimed = await session.execute(
            update(ImportJob)
            .where(ImportJob.id == job_id)
            .values(**values)
            .returning(ImportJob.status, ImportJob.attempts)
            .execution_options(synchronize_session=False)
        )
        new_status, attempts = claimed.one()
        if new_status == ImportJobStatus.RUNNING:
            return ClaimedJob(id=job_id, attempt=attempts)


def _in_seconds(seconds: Any) -> Any:
    """The database's wall clock, that many seconds from now."""
    return func.clock_timestamp() + func.make_interval(0, 0, 0, 0, 0, 0, seconds)


def _fenced(claimed: ClaimedJob) -> tuple[Any, ...]:
    """The conditions every outcome write needs: running, at the attempt this worker claimed."""
    return (
        ImportJob.id == claimed.id,
        ImportJob.status == ImportJobStatus.RUNNING,
        ImportJob.attempts == claimed.attempt,
    )


async def succeed_job(session: AsyncSession, claimed: ClaimedJob, result: ImportResult) -> bool:
    """Marks the job succeeded with its result and batch and clears its bytes.

    Returns False, writing nothing, when this worker no longer holds the job."""
    outcome = await session.execute(
        update(ImportJob)
        .where(*_fenced(claimed))
        .values(
            status=ImportJobStatus.SUCCEEDED,
            result=result.model_dump(mode="json"),
            import_batch_id=result.batch_id,
            error=None,
            raw_bytes=None,
            finished_at=func.clock_timestamp(),
        )
        .execution_options(synchronize_session=False)
    )
    return bool(outcome.rowcount)  # type: ignore[attr-defined]


async def fail_job(
    session: AsyncSession,
    claimed: ClaimedJob,
    status: int,
    code: ErrorCode,
    detail: str | BalanceConflict,
    details: ErrorDetails = None,
) -> bool:
    """Marks the job failed for good with its error and clears its bytes; no failure is counted.

    Returns False, writing nothing, when this worker no longer holds the job."""
    outcome = await session.execute(
        update(ImportJob)
        .where(*_fenced(claimed))
        .values(
            status=ImportJobStatus.FAILED,
            error=error_json(status, code, detail, details),
            raw_bytes=None,
            finished_at=func.clock_timestamp(),
        )
        .execution_options(synchronize_session=False)
    )
    return bool(outcome.rowcount)  # type: ignore[attr-defined]


async def fail_counted(
    session: AsyncSession,
    claimed: ClaimedJob,
    status: int,
    code: ErrorCode,
    detail: str | BalanceConflict,
    details: ErrorDetails = None,
) -> ImportJobStatus | None:
    """Counts a failure: requeues the job 10 s out, then 60 s out, and fails it on the third.

    Returns the job's new status, or None, writing nothing, when this worker no longer
    holds the job."""
    final = ImportJob.failures + 1 >= MAX_FAILURES
    delay = case((ImportJob.failures == 0, FIRST_RETRY_SECONDS), else_=SECOND_RETRY_SECONDS)
    outcome = await session.execute(
        update(ImportJob)
        .where(*_fenced(claimed))
        .values(
            status=case((final, ImportJobStatus.FAILED.value), else_=ImportJobStatus.QUEUED.value),
            failures=ImportJob.failures + 1,
            error=error_json(status, code, detail, details),
            run_after=func.clock_timestamp()
            + func.make_interval(0, 0, 0, 0, 0, 0, cast(delay, Float)),
            raw_bytes=case((final, None), else_=ImportJob.raw_bytes),
            finished_at=case((final, func.clock_timestamp()), else_=None),
        )
        .returning(ImportJob.status)
        .execution_options(synchronize_session=False)
    )
    row = outcome.first()
    return None if row is None else ImportJobStatus(row.status)


async def requeue_busy(session: AsyncSession, claimed: ClaimedJob) -> bool:
    """Puts the job back 10 s out because the account's lock was busy; no failure is counted.

    Returns False, writing nothing, when this worker no longer holds the job."""
    outcome = await session.execute(
        update(ImportJob)
        .where(*_fenced(claimed))
        .values(
            status=ImportJobStatus.QUEUED,
            run_after=func.clock_timestamp()
            + func.make_interval(0, 0, 0, 0, 0, 0, BUSY_RETRY_SECONDS),
        )
        .execution_options(synchronize_session=False)
    )
    return bool(outcome.rowcount)  # type: ignore[attr-defined]


async def seconds_until_claimable(session: AsyncSession) -> float | None:
    """Seconds until the earliest moment a job becomes claimable, 0 if one is now.

    Uses the same rule as the claim: a due job held back by an earlier job of its account
    does not count, so a retry delay is waited out rather than spun on. None when no job
    is in flight."""
    seconds = await session.scalar(_NEXT_CLAIMABLE, {"lease": LEASE_SECONDS})
    return None if seconds is None else float(seconds)
