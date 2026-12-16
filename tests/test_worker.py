"""Worker tests: all of them really commit, listen on a second connection and wait on a clock."""

import asyncio
import logging
import os
import signal
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import engine
from app.errors import ErrorCode
from app.jobs import claim_job, enqueue_import, fail_counted, seconds_until_claimable
from app.models import ImportJobStatus
from app.runner import RunOutcome, run_next
from app.worker import Worker, backoff, logger
from tests.real_commits import RealDb
from tests.test_ingest import TWO_ROWS
from tests.test_runner import csv_bytes
from tests.test_runner_real import Pause, read_job

pytestmark = pytest.mark.asyncio(loop_scope="session")

WAIT = 5.0
ROOT = Path(__file__).resolve().parent.parent


async def commit_upload(real: RealDb, account_id: int, lines: list[str] | None = None) -> int:
    """Commits an upload and returns its job id."""
    async with real.session() as session:
        job = await enqueue_import(session, account_id, "export.csv", csv_bytes(lines or TWO_ROWS))
        await session.commit()
    assert job is not None
    return job.id


async def status_of(real: RealDb, job_id: int) -> ImportJobStatus:
    """The job's status, read on a fresh connection."""
    return (await read_job(real, job_id)).status


async def until(check: Callable[[], Awaitable[bool]], seconds: float = WAIT) -> None:
    """Polls a condition on the test's own clock until it holds, or fails after the limit."""
    async with asyncio.timeout(seconds):
        while not await check():
            await asyncio.sleep(0.05)


async def succeeded(real: RealDb, job_id: int) -> bool:
    """Whether the job has succeeded."""
    return await status_of(real, job_id) is ImportJobStatus.SUCCEEDED


def start(real: RealDb, worker: Worker) -> asyncio.Task[None]:
    """Runs the worker as a task the test's finalizer will cancel."""
    task = asyncio.create_task(worker.run())
    real.track_task(task)
    return task


async def test_a_committed_enqueue_wakes_an_idle_worker(real: RealDb) -> None:
    account_id = await real.account()
    worker = Worker()
    start(real, worker)
    await asyncio.wait_for(worker.idle.wait(), WAIT)

    job_id = await commit_upload(real, account_id)

    await until(lambda: succeeded(real, job_id), WAIT)
    worker.stop()


async def test_a_job_enqueued_before_the_worker_starts_is_drained_at_startup(
    real: RealDb,
) -> None:
    account_id = await real.account()
    job_id = await commit_upload(real, account_id)
    worker = Worker()

    task = start(real, worker)

    await until(lambda: succeeded(real, job_id), WAIT)
    worker.stop()
    await asyncio.wait_for(task, WAIT)


async def test_a_requeued_job_backdated_to_due_runs_on_the_next_wake_up(real: RealDb) -> None:
    account_id = await real.account()
    job_id = await commit_upload(real, account_id)
    async with real.session() as session:  # one counted failure: due again in 10 s
        claimed = await claim_job(session)
        assert claimed is not None
        await fail_counted(session, claimed, 500, ErrorCode.INTERNAL, "boom")
        await session.commit()
    worker = Worker(max_wait=0.3)
    start(real, worker)
    await asyncio.wait_for(worker.idle.wait(), WAIT)
    assert await status_of(real, job_id) is ImportJobStatus.QUEUED

    async with real.session() as session:
        await session.execute(
            text("UPDATE import_jobs SET run_after = clock_timestamp() - interval '1 second'")
        )
        await session.commit()

    await until(lambda: succeeded(real, job_id), WAIT)
    worker.stop()


async def test_the_wait_is_the_first_jobs_remaining_delay_not_zero(real: RealDb) -> None:
    account_id = await real.account()
    first = await commit_upload(real, account_id)
    await commit_upload(real, account_id, [*TWO_ROWS[:2]])  # a later, due job on the account
    async with real.session() as session:
        claimed = await claim_job(session)
        assert claimed is not None
        assert claimed.id == first
        await fail_counted(
            session, claimed, 500, ErrorCode.INTERNAL, "boom"
        )  # first job: due in 10 s
        await session.commit()

    async with real.session() as session:
        until_next = await seconds_until_claimable(session)
    worker = Worker()
    wait = await worker.wait_seconds()

    assert until_next is not None
    assert 9 < until_next <= 10
    assert 9 < wait <= 10


async def test_a_stop_during_a_job_lets_it_finish_and_ends_the_loop(real: RealDb) -> None:
    account_id = await real.account()
    pause = Pause()

    async def run_paused(session: AsyncSession) -> RunOutcome | None:
        return await run_next(session, importer=pause)

    worker = Worker(run_next_job=run_paused)
    task = start(real, worker)
    await asyncio.wait_for(worker.idle.wait(), WAIT)
    job_id = await commit_upload(real, account_id)
    await asyncio.wait_for(pause.entered.wait(), WAIT)

    worker.stop()
    await asyncio.sleep(0.2)
    assert not task.done()  # the job in hand is not cancelled
    pause.release.set()
    await asyncio.wait_for(task, WAIT)

    assert await status_of(real, job_id) is ImportJobStatus.SUCCEEDED


async def test_a_closed_listen_connection_is_reopened_and_the_outage_job_still_runs(
    real: RealDb,
) -> None:
    account_id = await real.account()
    worker = Worker(max_wait=0.3, retry_initial=0.05)
    start(real, worker)
    await asyncio.wait_for(worker.idle.wait(), WAIT)
    assert worker._listen is not None
    await worker._listen.close()

    job_id = await commit_upload(real, account_id)  # its notification goes nowhere

    await until(lambda: succeeded(real, job_id), WAIT)
    assert worker._listen is not None
    assert not worker._listen.closed
    worker.stop()


async def test_a_drain_that_raises_once_is_logged_and_the_loop_carries_on(
    real: RealDb, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Alembic's env.py configures logging when the schema is built, which disables loggers
    # that already exist; the worker never runs it, so only the test has to undo that.
    monkeypatch.setattr(logger, "disabled", False)
    account_id = await real.account()
    job_id = await commit_upload(real, account_id)
    calls = 0

    async def flaky(session: AsyncSession) -> RunOutcome | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("the database is restarting")
        return await run_next(session)

    worker = Worker(run_next_job=flaky, retry_initial=0.05)
    with caplog.at_level(logging.ERROR, logger="app.worker"):
        start(real, worker)
        await until(lambda: succeeded(real, job_id), WAIT)

    assert any(r.exc_info and "restarting" in str(r.exc_info[1]) for r in caplog.records)
    worker.stop()


@pytest.mark.parametrize(
    ("failures", "seconds"),
    [(1, 1.0), (2, 2.0), (3, 4.0), (5, 16.0), (6, 30.0), (2000, 30.0), (10**6, 30.0)],
)
async def test_backoff_doubles_from_the_initial_delay_up_to_the_cap(
    failures: int, seconds: float
) -> None:
    """A long outage must not overflow: the 1,025th failure used to end the worker."""
    assert backoff(failures, 1.0, 30.0) == seconds


async def test_a_loop_that_keeps_failing_waits_longer_each_time(real: RealDb) -> None:
    calls = 0

    async def broken(session: AsyncSession) -> RunOutcome | None:
        nonlocal calls
        calls += 1
        raise RuntimeError("down")

    worker = Worker(run_next_job=broken, retry_initial=0.1, retry_cap=0.4)
    task = start(real, worker)

    await asyncio.sleep(1.0)
    worker.stop()
    await asyncio.wait_for(task, WAIT)

    # Waits of 0.1, 0.2, 0.4, 0.4 ...: a handful of tries, not a spin.
    assert 3 <= calls <= 6


async def test_the_worker_process_imports_a_job_and_exits_zero_on_sigterm(real: RealDb) -> None:
    account_id = await real.account()
    job_id = await commit_upload(real, account_id)
    env = {**os.environ, "DATABASE_URL": settings.database_url, "API_TOKEN": settings.api_token}
    process = subprocess.Popen(
        [sys.executable, "-m", "app.worker"], cwd=ROOT, env=env, stderr=subprocess.PIPE
    )
    real.track_process(process)

    await until(lambda: succeeded(real, job_id), 30)
    process.send_signal(signal.SIGTERM)
    code = await asyncio.wait_for(asyncio.to_thread(process.wait), 10)

    assert code == 0


async def test_the_engine_checks_a_pooled_connection_before_using_it() -> None:
    assert engine.pool._pre_ping is True
