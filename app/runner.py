"""Runs one claimed import job: lock and fence it, import, and record the outcome."""

import enum
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.exc import DataError, DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import LOCK_CONFLICT_DETAIL, RETRYABLE_LOCK_ERRORS
from app.importer import AccountBusy, ImportRejected, import_csv
from app.jobs import (
    ClaimedJob,
    claim_job,
    fail_counted,
    fail_job,
    requeue_busy,
    succeed_job,
)
from app.models import ImportJob, ImportJobStatus
from app.schemas import ImportResult

STATEMENT_TIMEOUT = "57014"
STATEMENT_TIMEOUT_DETAIL = "The database cancelled a statement that ran too long."

Importer = Callable[[AsyncSession, int, bytes, str], Awaitable[ImportResult]]


class RunOutcome(enum.StrEnum):
    """What a run did to its job."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RETRIED = "retried"
    BUSY = "busy"
    LOST = "lost"


MAX_DETAIL_CHARS = 500
"""The longest error detail stored on a job; an exception's message has no bound of its own."""
UNSTORABLE_VALUE_DETAIL = "The file holds a value the database cannot store"


def _driver_message(exc: DBAPIError) -> str:
    """The driver's own one-line message, without the statement or its bound row values."""
    primary = getattr(getattr(exc.orig, "diag", None), "message_primary", None)
    lines = str(primary or exc.orig or "").splitlines()
    return lines[0] if lines else ""


def _capped(detail: str) -> str:
    """The detail, cut to the stored maximum."""
    if len(detail) <= MAX_DETAIL_CHARS:
        return detail
    return detail[: MAX_DETAIL_CHARS - 1] + "…"


def describe(exc: Exception) -> tuple[int, str]:
    """The status and detail stored for an unexpected exception.

    A database error is described by the driver's message alone: SQLAlchemy's own text
    appends the statement and its parameters, which are rows of the uploaded file."""
    if isinstance(exc, DBAPIError):
        sqlstate = getattr(exc.orig, "sqlstate", None)
        if sqlstate in RETRYABLE_LOCK_ERRORS:
            return 409, LOCK_CONFLICT_DETAIL
        if sqlstate == STATEMENT_TIMEOUT:
            return 500, STATEMENT_TIMEOUT_DETAIL
        return 500, _capped(f"{type(exc).__name__}: {_driver_message(exc)}")
    return 500, _capped(f"{type(exc).__name__}: {exc}")


async def run_claimed(
    session: AsyncSession, claimed: ClaimedJob, *, importer: Importer = import_csv
) -> RunOutcome:
    """Imports a claimed job's file and records the outcome; the session is left idle.

    The import transaction starts by locking the job row and checking it is still running
    at the claimed attempt, and holds that lock to the end. On success the import and the
    job's `succeeded` mark commit together. A failure is written in a fresh transaction
    after the import has been rolled back, fenced the same way."""
    row = (
        await session.execute(
            select(ImportJob.account_id, ImportJob.filename, ImportJob.raw_bytes)
            .where(
                ImportJob.id == claimed.id,
                ImportJob.status == ImportJobStatus.RUNNING,
                ImportJob.attempts == claimed.attempt,
            )
            .with_for_update()
        )
    ).first()
    if row is None or row.raw_bytes is None:
        await session.rollback()
        return RunOutcome.LOST

    try:
        result = await importer(session, row.account_id, row.raw_bytes, row.filename)
        if not await succeed_job(session, claimed, result):
            await session.rollback()
            return RunOutcome.LOST
        await session.commit()
        return RunOutcome.SUCCEEDED
    except AccountBusy:
        await session.rollback()
        outcome = RunOutcome.BUSY if await requeue_busy(session, claimed) else RunOutcome.LOST
    except ImportRejected as exc:
        await session.rollback()
        status = int(exc.status)
        if exc.transient:
            retried = await fail_counted(session, claimed, status, exc.detail)
            outcome = _after_counted(retried)
        else:
            failed = await fail_job(session, claimed, status, exc.detail)
            outcome = RunOutcome.FAILED if failed else RunOutcome.LOST
    except DataError as exc:
        # The database refused a value in the file itself; another attempt cannot help.
        await session.rollback()
        detail = _capped(f"{UNSTORABLE_VALUE_DETAIL}: {_driver_message(exc)}")
        failed = await fail_job(session, claimed, 422, detail)
        outcome = RunOutcome.FAILED if failed else RunOutcome.LOST
    except Exception as exc:
        await session.rollback()
        status, detail = describe(exc)
        outcome = _after_counted(await fail_counted(session, claimed, status, detail))
    await session.commit()
    return outcome


def _after_counted(status: ImportJobStatus | None) -> RunOutcome:
    """What a counted failure did: requeued the job, failed it for good, or found it lost."""
    if status is None:
        return RunOutcome.LOST
    return RunOutcome.FAILED if status is ImportJobStatus.FAILED else RunOutcome.RETRIED


async def run_next(
    session: AsyncSession, only: int | None = None, *, importer: Importer = import_csv
) -> RunOutcome | None:
    """Claims the next claimable job (or only job `only`), commits the claim and runs it.

    Returns None when nothing was claimable. The claim is committed before the import
    starts, so a poller sees `running`."""
    claimed = await claim_job(session, only)
    await session.commit()
    if claimed is None:
        return None
    return await run_claimed(session, claimed, importer=importer)
