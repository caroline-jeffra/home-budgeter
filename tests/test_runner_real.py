"""Runner tests that need real commits: locks, a second connection and a dying worker."""

import asyncio
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.importer import import_csv
from app.jobs import ClaimedJob, claim_job, enqueue_import
from app.models import ImportBatch, ImportJob, ImportJobStatus, Transaction
from app.runner import RunOutcome, run_claimed, run_next
from tests.real_commits import RealDb
from tests.test_ingest import TWO_ROWS
from tests.test_runner import csv_bytes

pytestmark = pytest.mark.asyncio(loop_scope="session")

WAIT = 10


class Pause:
    """An importer that does the real import, then holds the transaction open until released."""

    def __init__(self) -> None:
        """Starts unreleased, with no connection noted yet."""
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.pid = 0

    async def __call__(
        self, session: AsyncSession, account_id: int, raw: bytes, filename: str
    ) -> Any:
        """Imports, notes the connection's backend pid, and waits."""
        result = await import_csv(session, account_id, raw, filename)
        self.pid = int(await session.scalar(text("SELECT pg_backend_pid()")) or 0)
        self.entered.set()
        await self.release.wait()
        return result


async def queue_file(real: RealDb, account_id: int) -> int:
    """Commits an upload of TWO_ROWS for the account and returns its job id."""
    async with real.session() as session:
        job = await enqueue_import(session, account_id, "export.csv", csv_bytes(TWO_ROWS))
        await session.commit()
    assert job is not None
    return job.id


async def backdate_claim(real: RealDb, job_id: int) -> None:
    """Moves the job's claim past the lease, in a committed write."""
    async with real.session() as session:
        await session.execute(
            text("UPDATE import_jobs SET claimed_at = clock_timestamp() - interval '3 minutes'"),
        )
        await session.commit()


async def read_job(real: RealDb, job_id: int) -> ImportJob:
    """Reads the job on a fresh connection."""
    async with real.session() as session:
        return await session.get_one(ImportJob, job_id, populate_existing=True)


async def counts(real: RealDb, account_id: int) -> tuple[int, int]:
    """Transactions and batches stored for the account, read on a fresh connection."""
    async with real.session() as session:
        transactions = await session.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.account_id == account_id)
        )
        batches = await session.scalar(
            select(func.count())
            .select_from(ImportBatch)
            .where(ImportBatch.account_id == account_id)
        )
    assert transactions is not None
    assert batches is not None
    return transactions, batches


async def test_an_account_lock_held_elsewhere_requeues_without_a_counted_failure(
    real: RealDb,
) -> None:
    account_id = await real.account()
    job_id = await queue_file(real, account_id)
    holder = real.session()
    await holder.execute(select(func.pg_advisory_xact_lock(account_id)))

    outcome = await run_next(real.session(), job_id)
    await holder.rollback()

    assert outcome is RunOutcome.BUSY
    job = await read_job(real, job_id)
    assert (job.status, job.failures, job.attempts) == (ImportJobStatus.QUEUED, 0, 1)
    assert await counts(real, account_id) == (0, 0)


async def test_a_job_past_its_lease_is_not_claimed_while_its_first_run_holds_the_row(
    real: RealDb,
) -> None:
    account_id = await real.account()
    job_id = await queue_file(real, account_id)
    first = real.session()
    claimed = await claim_job(first)
    await first.commit()
    assert claimed == ClaimedJob(id=job_id, attempt=1)
    await backdate_claim(real, job_id)
    pause = Pause()
    task = asyncio.create_task(run_claimed(first, claimed, importer=pause))
    real.track_task(task)
    await asyncio.wait_for(pause.entered.wait(), WAIT)

    stolen = await claim_job(real.session())

    assert stolen is None
    pause.release.set()
    assert await asyncio.wait_for(task, WAIT) is RunOutcome.SUCCEEDED
    job = await read_job(real, job_id)
    assert (job.status, job.attempts, job.failures) == (ImportJobStatus.SUCCEEDED, 1, 0)


async def test_a_run_whose_connection_dies_stores_nothing_and_the_job_is_imported_later(
    real: RealDb,
) -> None:
    account_id = await real.account()
    job_id = await queue_file(real, account_id)
    first = real.session()
    claimed = await claim_job(first)
    await first.commit()
    assert claimed is not None
    pause = Pause()
    task = asyncio.create_task(run_claimed(first, claimed, importer=pause))
    real.track_task(task)
    await asyncio.wait_for(pause.entered.wait(), WAIT)
    async with real.session() as killer:
        await killer.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pause.pid})
    task.cancel()  # the worker is gone: no outcome is written
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await counts(real, account_id) == (0, 0)
    stuck = await read_job(real, job_id)
    assert (stuck.status, stuck.attempts) == (ImportJobStatus.RUNNING, 1)
    assert await claim_job(real.session()) is None  # still inside its lease

    await backdate_claim(real, job_id)
    assert await run_next(real.session()) is RunOutcome.SUCCEEDED

    job = await read_job(real, job_id)
    assert (job.status, job.attempts, job.failures) == (ImportJobStatus.SUCCEEDED, 2, 1)
    assert await counts(real, account_id) == (2, 1)
